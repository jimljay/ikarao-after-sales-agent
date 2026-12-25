"""Serial prefixes describe a product family, never a hardware revision or purchase."""
import re

COLORS = {'BK': '黑色', 'GD': '金色', 'SL': '', 'BE': ''}
PREFIX = r'(?:(?:BK|GD|SL)(?:X0?[12]|S0?[123])|BES2)'
TOKEN = re.compile(r'(?<![A-Za-z0-9_-])(' + PREFIX + r')([A-Z0-9-]{0,46})(?![A-Za-z0-9_-])', re.I | re.ASCII)
# A prefix alone is useful for identifying the family, but is never a full SN.
BARE_SERIAL = re.compile(r'(?<![A-Za-z0-9_-])(' + PREFIX + r'(?=[A-Z0-9-]*\d)[A-Z0-9-]{4,46})(?![A-Za-z0-9_-])', re.I | re.ASCII)


# Bare values are accepted only for observed encodings. The local shipment
# report links these prefixes to their model; dated device labels also attest
# the S3b, X1aUSA and older numeric X01 forms. Preserve the printed case.
_SHIPPED_SERIAL = re.compile(
    r'(?:(?:BKX1b|BKX2[abd]|BKS[12]a|BKS3[ab]|GDS[12]a|BES2a|BKX1aUSA)[0-9]{11}'
    r'|BKX01[0-9]{13})', re.I | re.ASCII)
_SERIAL_LABEL = re.compile(r'(?:\bserial(?:[ \t]*(?:number|no\.?))?|\bs[ \t]*/?[ \t]*n|序列[号號])'
                           r'[ \t:：#/=-]*(?:is\s+)?(?:\n[ \t]*)?$',re.I)


# Only isolated, explicitly labelled image readings can use the positional rule.
_IMAGE_LABEL = re.compile(r'^[ \t]*(?:serial[ \t]+(?:number|no\.?)|s[ \t]*/?[ \t]*n|序列[号號])[ \t]*[:：#/]?[ \t]*(?:\n[ \t]*)?'
                          r'((?:(?:BK|GD|SL)[XS]|BES)[a-z0-9-]{4,47})[ \t]*$', re.I | re.M | re.ASCII)


def image_serial_readings(text):
    for match in _IMAGE_LABEL.finditer(text):
        raw = match[1]
        if not any(c.isdigit() for c in raw[4:]):
            continue
        value = raw[:3] + '1' + raw[4:] if raw[3] == 'I' else raw
        yield raw, value if BARE_SERIAL.fullmatch(value) else None


_OTHER_ID = re.compile(
    r'(?:\b(?:fnsku|sku|asin|upc|ean|order|tracking|invoice|receipt|ticket|reference|shipment|part|activation|redemption|coupon|promo|licen[cs]e|voucher|verification|confirmation|parcel|waybill|model|mac(?: address)?|version|firmware)'
    r'(?:\s*(?:number|id|no\.?|code|key|reference))?|\b(?:commande|suivi|bestellnummer|sendungsnummer|pedido|seguimiento|trackingnummer)|激活码|兑换码|验证码|快递号|版本|物理地址|订单(?:号|编号)?|物流单号|运单号|快递单号|商品编码|订单号码)'
    r'[\s:：#/=-]*(?:is\s+)?$', re.I)
_LINK = re.compile(r'(?:https?://|www\.|[^\s<>@]{1,254}@|[^\s<>/]{1,254}\.[a-z]{2,}/)[^\s<>]*',re.I)


def other_identifiers(text):
    return {m[0] for m in BARE_SERIAL.finditer(text)
            if _OTHER_ID.search(text[max(0,m.start()-80):m.start()])}


def matches(text, *, complete=False, conflict_check=False):
    """Reject URL/mailbox tokens and non-serial labels at the actual match position."""
    if not TOKEN.search(text):
        return
    links=iter(_LINK.finditer(text))
    link=next(links,None)
    for match in (BARE_SERIAL if complete else TOKEN).finditer(text):
        while link and link.end()<=match.start():
            link=next(links,None)
        if link and link.start()<match.end():
            continue
        if _OTHER_ID.search(text[max(0,match.start()-80):match.start()]):
            continue
        prefix = text[max(0,match.start()-80):match.start()]
        separator = text[max(0,match.start()-1):match.start()]
        if separator=='@' or separator=='/' and not _SERIAL_LABEL.search(prefix):
            continue
        token = match[0]
        suffix = text[match.end():match.end()+24]
        if re.match(r'[/@]|\.[A-Za-z0-9]+',suffix):
            continue
        suffix_present = complete or bool(match[2])
        if suffix_present and not conflict_check and not (_SHIPPED_SERIAL.fullmatch(token) or _SERIAL_LABEL.search(prefix)):
            continue
        yield match


def prefix_only(text):
    match=TOKEN.fullmatch(text or '')
    return bool(match and not match[2])


def hints(text, mid, method, *, serial_field=False):
    result = []
    if (serial_field or method=='manual') and BARE_SERIAL.fullmatch(text or ''):
        text='SN: '+text
    for match in matches(text or ''):
        prefix, suffix = match.groups()
        if suffix and not BARE_SERIAL.fullmatch(match[0]):
            continue
        code = prefix.upper()
        family = 'Break X' if code[2] == 'X' else 'Shell S'
        hint = dict(model=family+code[-1], color=COLORS[code[:2]], message_id=mid,
                    method=method, prefix_only=not suffix)
        if hint not in result:
            result.append(hint)
    return result


def normalize_label(line):
    """Join spaced digit groups only on an isolated serial label. Never substitute characters."""
    match=re.fullmatch(r'(\s*(?:(?:S\s*/?\s*N|Serial (?:number|no\.?)|序列号)\s*[:：#/]?\s*)?)'
                       r'('+PREFIX+r'[A-Z]?\d*(?:[ \t]+\d+){1,6})\s*',line,re.I)
    if match and len(re.sub(r'\s','',match[2]))>=12:
        return match[1]+re.sub(r'\s','',match[2])
    return line


def reading_parts(row):
    """Use individual serial scores without promoting the rest of a weak OCR result."""
    if row.get('barcode_conflict') or row.get('serial_conflict'):
        yield {**row,'confidence':None}
        return
    code=row.get('verified_code128')
    idx=row.get('barcode_line')
    lines=row.get('text','').split('\n') if code else []
    if (code and BARE_SERIAL.fullmatch(code) and row.get('kind')=='image' and
            isinstance(idx,int) and 0<=idx<len(lines) and lines[idx]=='SN: '+code):
        # Supply the corroborated line first for candidate de-duplication. This is
        # a checksum + exact visual text match, not a made-up numeric OCR score.
        yield {**row,'text':'SN: '+code,'code128_match':True}
        lines[idx]=''
        row={**row,'text':'\n'.join(lines)}
    if not row.get('sn_scores') or row.get('engine') not in {'apple-vision','tesseract','paddle-local'}:
        if row.get('engine') in {'apple-vision','tesseract'}:
            row={**row,'text':'\n'.join(normalize_label(line) for line in row['text'].split('\n'))}
        yield row
        return
    other=[]
    lines=row.get('text','').split('\n')
    for i,line in enumerate(lines):
        # If the value was scored separately, keep its field label. Attaching
        # only that label avoids promoting another field with the serial's score.
        if i and BARE_SERIAL.fullmatch(line.strip()):
            previous=lines[i-1].strip()
            label=_OTHER_ID.fullmatch(previous) or _SERIAL_LABEL.fullmatch(previous)
            if label:
                line=label[0]+': '+line.strip()
        if str(i) in row['sn_scores']:
            yield {**row,'text':line,'confidence':row['sn_scores'][str(i)]}
        else:
            other.append(line)
    if other:
        yield {**row,'text':'\n'.join(other)}


def compatible(model, family):
    return bool(re.fullmatch(r'(?:Ikarao\s+)?'+re.escape(family)+r'(?:\s*[（(]?WBT\d+[A-Z]*[）)]?)?',model.strip(),re.I))


def multiple_devices(text):
    return bool(re.search(
        r'(?i)\b(?:both|two|multiple|different|[2-9])\s+(?:(?:different|separate|distinct|my|of my)\s+)?'
        r'(?:devices|machines|speakers|units|serial numbers|S/?Ns)\b'
        r'|\b(?:original|old) (?:device|speaker|unit|machine)\b[^.!?\n]{0,45}\b(?:and|vs\.?)\b[^.!?\n]{0,22}\breplacement\b'
        r'|(?:两|二|多|[2-9])[台个支](?:不同的?)?(?:机器|设备|音箱|音响|序列号|SN)',text))


def subject_facts(subject,turn,view):
    """A subject is evidence for this turn only. Do not import orders from it."""
    if not subject or turn.get('profile_file'):
        return []
    from app.workbench_features import extract_candidates
    isolated={'thread_id':view['thread_id'],'turns':[{'id':turn.get('id',''),'subject':subject,'body':''}]}
    return [c for c in extract_candidates(isolated) if c['field']=='serial_number']


def serial_context(view, latest, profile, text, subject=''):
    """Read only same-message customer evidence, including already available file readings."""
    mid = latest.get('id','')
    if multiple_devices(text):
        return []
    items = hints(text, mid, 'customer_mail')
    if subject:
        items.extend(hints(subject,mid,'customer_subject'))
    for record in profile.get('purchases', []) + profile.get('product_clues', []):
        for item in record.get('evidence', []):
            if (mid and item.get('message_id') == mid and item.get('thread_id') == view['thread_id']
                    and item.get('field') == 'serial_number' and item.get('method') == 'attachment_ocr'
                    and item.get('reading_status') == 'read' and item.get('reading_reliability') in {'text','high_confidence_ocr'}):
                items.extend(hints(item['value'],mid,'attachment_ocr',serial_field=True))
    for reading in trusted_readings(view,mid):
        items.extend(hints(reading['text'],mid,'attachment_ocr'))
    return [h for i,h in enumerate(items) if h not in items[:i]]


def reliability(row):
    # DOCX/XLSX extraction can mix typed text and unscored OCR from embedded images.
    if row.get('engine') in {'text','pdf-text','xlsx-text','docx-text'} and not row.get('embedded_images_read'):
        return 'text'
    if row.get('code128_match'):
        return 'high_confidence_ocr'
    confidence=row.get('confidence')
    if type(confidence) in (int,float) and .85 <= confidence <= 1:
        return 'high_confidence_ocr'
    return 'needs_review'


def trusted_readings(view,mid):
    for row in view.get('attachment_readings') or []:
        if (mid and row.get('message_id') == mid and row.get('status') == 'read' and row.get('text')
                and row.get('thread_id',view.get('thread_id')) == view.get('thread_id')):
            for part in reading_parts(row):
                if reliability(part) != 'needs_review':
                    yield part


def apply(value, items):
    """Preserve explicit/manual choices. Never assign a disputed colour to a device."""
    value.update(sn_color='',sn_conflict=False)
    if not items:
        return value
    models = value.get('models',[])
    names = {h['model'] for h in items}
    colors = {h['color'] for h in items}
    item = items[0]
    name = item['model']
    mismatch = models and (len(models)!=1 or not compatible(models[0],name))
    value['sn_conflict'] = bool(len(names)>1 or len(colors)>1 or mismatch)
    if not models and not value.get('manual') and len(names)==1:
        value.update(models=[name],status='identified',source={'method':'sn_prefix','message_id':item['message_id'],
                     'evidence_method':item['method']},source_message_ids=[item['message_id']],
                     model_sources=[{'model':name,'method':'sn_prefix','message_id':item['message_id']}])
    if not value['sn_conflict'] and value.get('models'):
        value['sn_color']=item['color']
    return value


def attachment_facts(view, mid, *, include_uncertain=False):
    from app.workbench_features import extract_candidates
    rows=trusted_readings(view,mid)
    if include_uncertain:
        rows=(part for raw in view.get('attachment_readings',[]) if mid and raw.get('message_id')==mid
              and raw.get('thread_id',view['thread_id'])==view['thread_id'] and raw.get('status')=='read'
              and raw.get('text') for part in reading_parts(raw))
    for row in rows:
        turn = {'id':mid,'body':row['text'],'profile_file':row.get('filename') or 'attachment',
                'profile_reading_status':'read','profile_reading_reliability':reliability(row)}
        for fact in extract_candidates({'thread_id':view['thread_id'],'turns':[turn]}):
            if fact['field']=='serial_number':
                yield fact


# Strip only the specific uncertainty phrase. An independent claim later in the
# sentence still goes through the same checks, even after a disclaimer.
_UNKNOWN_SILVER = re.compile(
    r'(?:不能|无法|不能够|不能单独|不足以|没法|尚未|难以)(?:仅凭(?:此|该)?\s*(?:SN|序列号)\s*)?'
    r'(?:确认|判断|确定|推断|看出|辨别|识别)(?:(?:该|此|您的?|这台)?(?:设备|产品|机器|机身|音箱|颜色|它))?'
    r'(?:是否|是不是|为不为|是)?(?:为|是|属于)?(?:银色|銀色)'
    r"|(?:cannot|can't|can’t|can not|unable to|does not|doesn['’]t|not enough to|insufficient to)\s+"
    r"(?:confirm|verify|establish|determine|show|indicate|tell(?: us)?|say)\s+"
    r"(?:(?:from|using|based on)\s+(?:the |your |this )?(?:serial number|s/?n)(?: alone)?\s+)?"
    r"(?:(?:whether|if|that)\s+)?(?:(?:the |your |this )?(?:unit|device|speaker|product|colou?r|it)\s*(?:is|['’]s)\s+)?"
    r"(?:a\s+)?silver\b", re.I)
_SERIAL_CONTEXT = re.compile(r'(?<![a-z0-9])(?:s/?n|serial(?: number)?|prefix)(?![a-z0-9])|序列号|序號|前缀|编码',re.I)
_BATCH_OR_REVISION = re.compile(
    r'20\d{2}\s*年\s*(?:\d{1,2}\s*月\s*)?(?:份|的|所)?\s*(?:生产|出厂|制造|批次|批产品)'
    r'|(?:较新|较旧|更新|更旧|最新|较早|较晚|新款|老款|新版|旧版|新一代|老一代)的?硬件(?:版本|版|代次|批次)?'
    r'|硬件(?:版本|版|代次)?(?:属于|是|为|比较|相对)?(?:较新|较旧|更新|更旧|最新|较早|较晚|新版|旧版)'
    r'|\b(?:newer|older|latest|earlier|later|recent|new|old|updated|upgraded)[ -]+hardware(?:[ -]+(?:revision|version|generation))?\b'
    r'|\bhardware(?: revision| version)?\s+(?:is|looks|seems)\s+(?:newer|older|more recent)\b'
    r'|\b(?:20\d{2}\s+(?:production |manufacturing |factory )?(?:batch|run|lot|build)|'
    r'(?:batch|built|production run|manufacturing lot)\s+(?:from |of |in )?(?:[a-z]+ )?20\d{2})\b',re.I)
_UNCERTAIN = re.compile(r'无法|不能|不代表|不足以|不确定|无法得知|是否|不能据此|'
                        r"\b(?:cannot|can not|can['’]t|does not|doesn['’]t|unable to|whether|not enough to)\b",re.I)


def _serial_inference(body):
    for sentence in re.split(r'[。！？.!?\n]',body):
        if not (_SERIAL_CONTEXT.search(sentence) or TOKEN.search(sentence)):
            continue
        for clause in re.split(r'[，,；;]|但是|但|然而|\b(?:but|however|yet)\b',sentence,flags=re.I):
            if _BATCH_OR_REVISION.search(clause) and not _UNCERTAIN.search(clause):
                return True
    return False


_BLACK_SCREEN = re.compile(
    r"\b(?:screen|display)\b(?:\s+(?:is|was|went|goes|stays|stayed|turns|turned|remains|still|completely|totally))*\s+black\b"
    r"|(?:屏幕|显示屏)(?:是|一直|仍然|变成|全是|为)*黑色",re.I)


def color_question(text):
    """Only expose a decoded finish to drafting when it matters to this request."""
    text=_BLACK_SCREEN.sub('',text)
    return bool(re.search(
        r'\b(?:colou?r|finish|farbe|couleur|colore|cor|kleur)\b|颜色|顏色|配色|色違い|색상|'
        r'\b(?:is|was|which|what|want|ordered|sent|received|available|prefer)\b[^.!?\n]{0,60}'
        r'\b(?:black|gold|silver)\b(?!\s+(?:screen|display|out))|'
        r'(?:是否|是不是|是|买的|收到|要)(?:为|的)?(?:黑色|金色|银色)(?!屏幕)',text,re.I))


def model_without_finish(name):
    """Strip finish only on recognized model labels, never from staff-entered records."""
    match=re.fullmatch(r'(?i)(?:Ikarao\s+)?(?:(?:black|gold|silver|黑色|金色|银色)\s*)?'
                       r'((?:Break\s*X0?[12]|Shell\s*S0?[123])(?:\s+WBT\d+[A-Z]*)?)'
                       r'(?:[\s,，/（(\-]*(?:black|gold|silver|黑色|金色|银色)[）)]?)?',name)
    if match and re.search(r'black|gold|silver|黑色|金色|银色',name,re.I):
        return match[1]
    return name


_SERIAL_REQUEST = re.compile(
    r"\b(?:send|provide|share|supply|tell us|forward|submit|upload|confirm|resend|enter|include|"
    r"we (?:still )?(?:need|require)|(?:what is|what['’]s))\b"
    r"[^.!?;\n]{0,72}?\b(?:serial(?:[ -]*(?:number|no\.?|label|sticker|code|tag))?|s\s*/?\s*n)\b"
    r"|(?:请|能否|麻烦|需要|还缺).{0,22}?(?:序列号|序列號|S/?N\b)",re.I)
_OTHER_DEVICE = re.compile(
    r"\b(?:another|other|second|different|additional|replacement)\s+(?:device|unit|machine|speaker|microphone|mic)\b"
    r"|(?:另[一外]|第二|其他).{0,4}(?:台|支|设备|机器|麦克风)",re.I)
_NOT_REQUESTED = re.compile(
    r"\b(?:not|never|no need to|do not need to|don['’]t need to|without|instead of|rather than)\b"
    r"|\b(?:we|i) (?:can |will )?confirm\b|(?:不必|无需|不用|不需要|不要|不再需要|而非|不是)",re.I)


def asks_for_serial(body):
    """Check each request independently, excluding negations and another unit's serial."""
    # Keep numbered and bulleted identifiers in the same request as the lead-in.
    body = re.sub(r'\r?\n[ \t]*(?:[-*•]|\d{1,2}[.)、])[ \t]+', ' ', body)
    for sentence in re.split(r'[.!?;。！？；\n]|\bbut\b|但是',body,flags=re.I):
        for request in _SERIAL_REQUEST.finditer(sentence):
            context=sentence[:request.start()].rsplit(',',1)[-1] + request[0]
            if _NOT_REQUESTED.search(context) or _OTHER_DEVICE.search(sentence):
                continue
            return True
    return False


def reply_problem(body, inquiry, knowledge, *, color_relevant=True):
    """Check the final generated prose, including any reviewer/translation replacement."""
    items=inquiry.get('sn_hints') or []
    if not items or not body:
        return ''
    color=inquiry.get('sn_color','')
    colors=_BLACK_SCREEN.sub('',_UNKNOWN_SILVER.sub('',body))
    if (re.search(r'\b(?:silver|silber|argenté[e]?|platead[oa]|argento|pratead[oa]|zilver)\b|银色|銀色|银灰|シルバー|실버',colors,re.I)
            or color!='金色' and re.search(r'\bgold(?:en)?\b|金色|ゴールド',colors,re.I)
            or color!='黑色' and re.search(r'\bblack\b(?!\s+(?:screen|display|out))|黑色(?!屏幕)|ブラック',colors,re.I)):
        return '序列号无法证实回复中的颜色'
    if not color_relevant and re.search(
            r'\b(?:black|gold(?:en)?)\s+(?:ikarao|break|shell|speaker|device|unit|model|version|finish)\b|'
            r'\b(?:speaker|unit|device|model|colour|color|finish|[xs]0?[123])\b[^.!?\n]{0,20}'
            r'\b(?:black|gold(?:en)?)\b(?!\s+(?:screen|display|out|cable|wire|button|port))|'
            r'(?:黑色|金色)(?:的)?(?:Ikarao|Break|Shell|音箱|机器|设备|款)|'
            r'(?:机身|设备|音箱|型号|颜色|[XS]0?[123])(?:是|为|属于|的|[（(\s])*[黑金]色(?!屏幕)',colors,re.I):
        return '本轮未询问设备颜色，请直接回应客户问题'
    if _serial_inference(body):
        return '序列号不能证实生产批次或硬件新旧'
    if re.search(r'\b(?:manufactured|manufacturing date|production date|produced in|built in|made in|'
                 r'(?:first|second|third|fourth|\d+(?:st|nd|rd|th))[- ](?:gen|generation)|'
                 r'(?:generation|gen|hardware (?:revision|version))\s*[-:#]?\s*(?:[a-z]?\d+[a-z]?|[a-z])|20\d{2}\s+(?:edition|model|batch))\b'
                 r'|(?:生产|出厂|制造)(?:日期|时间|年份|于)|第[一二三四五六七八九十\d]+代|20\d{2}年.{0,10}(?:生产|出厂|制造)|硬件(?:版本|代次)[为是：:\s]*[A-Z0-9]',body,re.I):
        return '序列号不能证实生产日期、批次或硬件代际'
    stated=' '.join(inquiry.get('models',[])).upper()
    if any(code.upper() not in stated.split() for code in re.findall(r'\bWBT\d+[A-Z]*\b',body,re.I)):
        return '序列号不能确定硬件版本'
    voltages=re.findall(r'(?<![\d.])\d+(?:[.,]\d+)?\s*(?:volts?\b|v\b|伏特?)',body,re.I)
    if voltages and (inquiry.get('sn_conflict') or knowledge.get('requires_version')):
        facts=' '.join(str(ref.get('value','')) for ref in knowledge.get('references',[]))
        def norm(value):
            return re.sub(r'\s+','',re.sub(r'volts?|伏特?', 'v',value.lower())).replace(',','.')
        if inquiry.get('sn_conflict') or any(not re.search(r'(?<![\d.])'+re.escape(norm(v)),norm(facts)) for v in voltages):
            return '存在型号冲突或没有跨版本一致的电压依据'
    if inquiry.get('models') and not inquiry.get('sn_conflict') and re.search(
            r'\b(?:what|which)\s+(?:is\s+)?(?:your\s+|the\s+|device\s+|speaker\s+|exact\s+)*model\b|'
            r'\b(?:provide|send|share|tell us|confirm)\b.{0,26}\bmodel (?:name|number)\b|'
            r'(?:请|能否|麻烦).{0,12}(?:提供|告知|确认).{0,8}(?:设备|机器|产品|音箱)?型号',body,re.I):
        return '已能识别设备型号，回复仍在重复询问'
    return ''
