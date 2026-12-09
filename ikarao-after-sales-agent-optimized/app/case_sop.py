"""Route to bounded, reviewed procedure text. Never return email content as instructions."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from app.emotion_guardrails import SAFETY_ESCALATION_PATTERNS, clean_customer_text

VERSION = "0.3"
_RULES = json.loads((Path(__file__).resolve().parents[1] / "rules/case_sop.json").read_text("utf-8"))
_FORM = re.compile(r"(?:description of (?:the )?problem|customer message|problem description|问题描述)\s*[:：]\s*", re.I)
_NOTICE = re.compile(r"market research survey|daily (?:sales )?report|weekly (?:report|digest)|mailsuite daily|aggregated sales report|"
                     r"automatic reply|out of office|your (?:weekly )?billing statement|shopify payout|"
                     r"payout (?:is |was )?(?:on the way|sent)|的(?:交易|收入)款项|自动回复|销售日报")
_BOUNCE = re.compile(r"delivery status notification|mail delivery failed|undeliverable|mailbox (?:is )?full|邮件未递送|邮箱已满")
_ACK = re.compile(r"(?:thank you|thanks|many thanks|merci|谢谢|感谢)(?: so much| very much| for (?:your |the )?(?:help|support|update))?[!.。！\s]*")
_MANUAL = {"01.3", "01.4", "03.4", "06.3", "06.4", "10.3"}
# Specific goals precede symptoms. A notification or a form is never evidence of a resolution.
_PATTERNS = {
    "09.3": r"(?:delete|remove|erase|close|suppression|supprimer).{0,40}(?:account|personal data|compte)|privacy request|删除账号|注销账户|删除.*个人信息",
    "09.4": r"chargeback|payoneer|(?:refund|pay|free|gift|remov|delet|change).{0,90}(?:review\b|[15] ?star)|(?:review\b|[15] ?star).{0,90}(?:refund|pay|free|gift|delet|remov)|拒付|删评|返现|好评换",
    "09.2": r"(?:fourth|third|second) (?:attempt|complaint|request)|worst reviews|nobody (?:answered|responded)|called.{0,12}times|no (?:one )?(?:response|reply|answer).{0,25}(?:days|weeks|again)|ignored|promised.{0,30}(?:call|reply)|formal complaint|lawyer|is this a scam|reported this|多次催|失约|一直不回|投诉",
    "01.4": r"(?:\bcancel|\bstop\b|\bend\b|disable|turn off|résilier|取消|停止).{0,40}(?:subscription|renew|membership|vip|karafun|abonnement|续费|订阅|会员)|auto.?renew|续订|重复扣费",
    "01.3": r"already (?:redeemed|claimed|linked|activated|registered|used|bound)|(?:unknown|another|stranger.s) (?:e-?mail|account)|not (?:my|our) (?:e-?mail|account)|已兑换|陌生(?:账号|邮箱)|绑定了|已被领取",
    "08.4": r"(?:when|where|waiting|status|received|pending|still|update|failed|follow.up|no |haven't|not got).{0,55}(?:refund|money back)|refund.{0,50}(?:yet|fail|status|arrive|posted|credit|receive|pending|take|account|issued)|退款.{0,12}(?:到账|进度|失败|多久)|还没收到退款|催退款",
    "08.3": r"(?:need|want|request|like|prefer|urgent|please|can i).{0,30}(?:exchange|replace my|a replacement (?:machine|unit|speaker))|exchange request|换货|要求换新",
    "08.2": r"\breturn (?:this|the|a |an |my|your|it|label|request|and refund|shipping|for|process)|send (?:it|this|the machine) back|shipping label|退货|退件面单|退回商品|申请退款|要求退款|\brefund (?:me|my order)|(?:want|like|request|need).{0,18}(?:refund|money back)",
    "08.1": r"cancel (?:one|the second)|accidentally ordered two|cancel(?:lation)? (?:my |the |this |that |an |our )?(?:order|purchase)|order.{0,24}cancel|ordered (?:twice|by accident)|duplicate order|取消订单|重复下单|误下单",
    "07.2": r"(?:change|correct|wrong|update|old|original|new|modify|incorrect).{0,35}(?:address|recipient|shipping name)|address (?:be changed|was not changed|change|is wrong)|改址|修改.{0,5}(?:地址|收件人)|原地址|地址错误",
    "07.4": r"(?:missing|without|didn't (?:come with|include)|did not (?:include|come with)|not included|was no|only received).{0,42}(?:cord|adapter|mic|cable|charger|part|item|piece|accessor|stand)|(?:adapter|mic|cable|charger|cord).{0,30}(?:missing|not included)|缺件|少了|漏发|没附|没有附带",
    "06.4": r"(?:where|track|waiting|status|when|received|shipped|progress).{0,40}(?:replacement|repair)|(?:repair|replacement).{0,25}(?:status|tracking|progress|arrive)|sent .{0,22}back|returned (?:product|the|my|it)|寄修|维修进度|换机进度|寄回后",
    "07.3": r"(?:not received|never (?:arrived|received|got)|haven't (?:received|got)|did(?:n't| not) (?:arrive|receive|get))(?!.{0,18}(?:verification|reply|answer|email|code|6 months))|not (?:arrived|delivered)|shows? .?delivered|marked (?:as )?delivered|non.delivery|lost package|package (?:was )?stolen|未收到货|未送达|没收到包裹|显示.{0,4}(?:签收|送达)|物流停滞",
    "07.1": r"expedit|shipping speed|when.{0,30}(?:deliver|arriv|ship)|where.{0,16}(?:order|package|parcel)|order status|shipping status|status of my order|commercial invoice|nach ?forschungs? ?antrag|nachforschungs?auftrag|tracking (?:number|link)|\b(?:arriv|deliver|ship).{0,40}(?:by |before |in time|birthday|christmas|wedding)|多久.{0,6}到|到货|发货|快递|物流|加急",
    "06.1": r"warranty (?:card|registration|period|length|extension)|register(?:ing)? (?:my |the |a |our |new )*(?:product|device|machine|speaker|warranty|ikarao|shell|break)|product registration|how long.{0,20}warranty|登记保修|保修登记|保修卡|注册.{0,5}(?:产品|设备|保修)|保修注册|保修期",
    "06.3": r"(?:send|ship|resend|replace).{0,24}(?:both|cable and|adapter and|cord and)|separate packages|分包|补寄",
    "06.2": r"(?:\bbuy\b|\border\b|\bpurchase\b|sell|price|lost|need|replacement|available).{0,35}(?:cords?\b|cables?\b|chargers?\b|adapters?\b|stands?\b|remotes?\b|microphones?\b|\bmics?\b|parts?\b)|(?:cord|cable|charger|adapter|stand|microphone).{0,30}(?:available|for sale|sold separately)|单买|单卖|购买.{0,8}(?:配件|麦克风|电源|线)|丢了.{0,5}(?:线|充电器)",
    "03.4": r"cracked|shattered|broken screen|(?:screen|port|socket|connector|hinge).{0,22}(?:broke|damage|loose)|碎屏|屏幕.{0,8}(?:裂|碎|破损)|接口.{0,6}损坏",
    "04.3": r"(?:\bmic|receiver|麦克风|话筒).{0,70}(?:pair|blink|flash|闪|配对|连不上)|\bmic.{0,55}connect|(?:pairing|connect).{0,28}\bmic|won't pair|配对失败",
    "04.1": r"\b(?:both|two|neither|all|2) (?:of (?:the |my )?)?(?:mics?|microphones?)\b|双麦|两(?:支|个|只)麦",
    "04.2": r"\bmics?\b|microphones?|麦克风|话筒|换槽",
    "03.2": r"hold (?:a )?charge|battery (?:life|drain|dies|lasts)|unplug|only works?.{0,20}plugged|拔电|拔掉|掉电|续航",
    "03.3": r"touch ?screen.{0,28}(?:problem|issue|fail|not|unresponsive|fault|sensitivity|respond|working|stop)|touch.{0,15}(?:respond|lag)|screen.{0,24}(?:flicker|blank|respond|black)|触控|触屏|黑屏",
    "03.1": r"(?:won't|doesn't|can't|will not|cannot|not|stopped|unable to|does not|no longer).{0,26}(?:turn on|boot|power on|charg)|no power|no s[eé] enciende|l[aä]dt nicht|keeps turning off|charging (?:issue|problem)|won't start|无法开机|不开机|开不了机|充不进|充不了|不充电|无法充电",
    "02.2": r"(?:update|download|updating|install).{0,60}(?:stuck|progress|fail|loop|won't|not start|卡住|失败|不动)|(?:cannot|not|won't|can't) download|(?:connect|drop|los|slow|weak|no |poor|unstable).{0,32}wi-?fi|wi-?fi.{0,22}(?:problem|connection|issue|disconnect|not|fail|weak)|internet connection|connect to (?:the )?internet|联网|网络|下载失败|更新失败|更新卡",
    "02.4": r"\bmp[34]\b|usb (?:drive|stick|files?)|memory card|sd card|u盘|文件.{0,10}(?:识别|播放)",
    "02.3": r"crash|freez|frozen|playlist|keeps closing|can't play|(?:doesn't|won't) (?:open|play)|hängt bei|cannot cast|can't cast|cuts? out|闪退|卡顿|歌单|卡死|无法播放",
    "02.1": r"firmware|(?:app|software|system|kara ?fun|version).{0,45}(?:updat|upgrad|rollback|roll back)|(?:updat|upgrad|roll back).{0,45}(?:app|software|system|kara ?fun|version)|更新入口|更新.{0,10}(?:软件|系统|kara ?fun)|固件|版本更新|升级|软件更新|系统更新|回退",
    "01.2": r"période.{0,16}essai|inscrire|verification|confirmation (?:mail|email|code)|activation (?:failed|loop)|(?:can't|cannot|unable to|trying to|tried).{0,22}(?:register|sign up|activate|redeem)|验证码|验证邮件|注册失败|激活失败|无法激活|注册循环",
    "01.1": r"activat(?:e|ion|ing)|redeem|free (?:trial|membership|subscription)|(?:6|six)[ -]?(?:free )?(?:months?|mois|monate|meses)|kara ?fun (?:vip|premium|subscription)|会员激活|激活会员|领取会员|免费会员|六个月|6个月",
    "04.4": r"no sound|audio output|(?:tv|hdmi|external speaker).{0,40}(?:sound|silent|no audio)|distort|无声|没声音|没有声音|杂音|音频延迟",
    "05.4": r"home (?:theat|cinema)|av receiver|hdmi|external speaker|connect.{0,30}(?:tv|television)|家庭影院|外接音箱|连接电视",
    "05.1": r"\bship there|\bship to\b|\bshipping to\b|where (?:can|could).{0,25}(?:buy|order)|(?:gift|birthday).{0,60}(?:country|switzerland|ship|buy|order)|跨国|哪里买|可以寄到",
    "05.2": r"mandarin|chinese (?:song|language)|song library|language|曲库|中文歌|语言|中文界面",
    "05.3": r"compatible|compatibility|features?|compare|comparison|difference between|key control|tempo control|different versions?|how does .{0,30}work|price (?:increase|jump)|before (?:buying|purchase)|does.{0,30}support|smule|discount|offer still|coupon|promo code|how (?:do|can) i use|功能|区别|兼容|优惠|折扣|怎么用",
    "10.3": r"wholesale|distribut(?:ion|or)|partnership|sponsorship|collaboration|bulk (?:purchase|order)|employee gift|批发|分销|商务合作|企业团购",
}
_SIGNALS = {key: re.compile(pattern, re.I) for key, pattern in _PATTERNS.items()}


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").lower().replace("’", "'").split())


def _select(text: str) -> list[str]:
    hits = [key for key, pattern in _SIGNALS.items() if pattern.search(text)]
    # Do not let broadly matching nouns override a specific action.
    if "01.4" in hits:
        hits = [k for k in hits if k not in {"01.1", "08.1"}]
    if any(k.startswith("02.") for k in hits) and not re.search(r"(?:also|and).{0,25}(?:activate|redeem)|还要激活|同时.{0,8}激活", text):
        hits = [k for k in hits if k != "01.1"]
    if "01.1" in hits and "07.3" in hits and not re.search(r"package|shipment|parcel|包裹", text):
        hits.remove("07.3")
    if "04.1" in hits and not re.search(r"charg|power|dock|light|slot|充电|灯|没电", text):
        hits.remove("04.1")
    if "04.2" in hits and ("04.1" in hits or "04.3" in hits or "06.2" in hits):
        hits.remove("04.2")
    if any(k in hits for k in ("04.1", "04.2", "04.3")) and not re.search(r"(?:machine|unit|speaker|主机).{0,18}(?:not|won't|can't|doesn't|no |不|无法).{0,10}(?:charg|power|充电|开机)", text):
        hits = [k for k in hits if k != "03.1"]
    if "08.4" in hits and re.search(r"return (?:and|for)|want to return|退货退款|(?:package|order|item) (?:has )?arrived.{0,50}want a refund", text):
        if "08.2" not in hits:
            hits.append("08.2")
        hits.remove("08.4")
    if re.search(r"(?:do not|don't|no longer) (?:want|need) (?:a )?refund|不想退款|不要退款", text):
        hits = [k for k in hits if k != "08.4"]
    if "08.4" in hits and "07.3" in hits and not re.search(r"package|order|parcel|包裹|未收到货", text):
        hits.remove("07.3")
    if "08.3" in hits or "08.2" in hits:
        hits = [k for k in hits if k != "08.1"]
    if "06.1" in hits and not re.search(r"karafun|会员", text):
        hits = [k for k in hits if not k.startswith("01.")]
    if "06.3" in hits and "06.2" in hits:
        hits.remove("06.2")
    if "06.2" in hits:
        hits = [k for k in hits if k != "06.4"]
    if "04.3" in hits and "06.2" in hits and re.search(r"won't pair|keeps? (?:blinking|flashing)|pairing issue|无法配对", text):
        hits.remove("06.2")
    if "06.4" in hits and "07.3" in hits and re.search(r"returned|sent .{0,22}back|退件", text):
        hits.remove("07.3")
    if "01.2" in hits or "01.3" in hits:
        hits = [k for k in hits if k != "01.1"]
    return hits


def _result(ids: list[str], disposition: str = "draft") -> dict:
    ids = list(dict.fromkeys(ids))[:3]
    if any(k in _MANUAL or k.startswith(("07.", "08.", "09.")) for k in ids):
        disposition = "manual"
    lines = []
    for key in ids:
        r = _RULES[key]
        lines.append(f"{key} {r['name']}｜首封 {r['first']} 后续 {r['next']} 验收 {r['close']}")
    if disposition == "manual":
        lines.append("需人工核实或处理。未执行的操作不可写成已完成。")
    elif disposition == "no_reply":
        lines.append("仅建议不回复。不得自动关闭、发送或改动已有草稿。")
    elif disposition == "review":
        lines.append("先结合原会话与附件核实当前诉求，不猜测，不自动忽略。")
    return {"version": VERSION, "ids": ids, "guidance": "\n".join(lines), "disposition": disposition}


def select_sop(latest: str, subject: str = "", history: str = "", *, current_safety: bool | None = None) -> dict:
    """Current customer text wins. Only use prior turns to resolve a follow-up."""
    raw = _normalize(clean_customer_text(latest or "", strip_signature=False))
    title = _normalize(subject)
    prior = _normalize(history)[-4000:]
    full = title + " " + raw
    if current_safety is True or (current_safety is None and any(p.search(full + " " + prior) for p in SAFETY_ESCALATION_PATTERNS)):
        return _result(["09.1"])
    if _BOUNCE.search(title) or re.search(r"delivery status notification|收件人邮箱已满", raw):
        return _result(["10.2"], "manual")
    marker = _FORM.search(raw)
    form = bool(marker or re.search(r"new (?:customer message|submission)|amazon product support|contact form|message from walmart|客服表单", full))
    if marker:
        raw = re.split(r"\*?\s*(?:send a photo|after-sales service|if you have any questions)", raw[marker.end():])[0]
    elif form:
        raw = re.split(r"\b(?:message|body|comments?)\s*:\s*", raw)[-1]
    if _ACK.fullmatch(raw) and not form:
        return _result(["10.4"], "review" if prior else "draft")
    if re.search(r"refund failed|failed refund|refund (?:was )?unsuccessful|退款失败", full):
        return _result(["08.4"])
    if re.search(r"security alert|security warning|安全提醒", title):
        return _result(["10.2"], "manual")
    hits = _select(raw)
    if not hits and _NOTICE.search(full) and not form and not re.search(r"\?|？|please help|can you|help me|请问|帮我|chargeback|拒付", raw):
        return _result(["10.2"], "no_reply")
    if not form and re.search(r"warehouse|退件已|仓库", raw) and re.search(r"refund|退款", prior) and not hits:
        hits = ["08.4"]
    if not form and not hits:
        hits = _select(title)
        if not hits and title.strip() in {"refund", "refund request", "退款"}:
            hits = ["08.4"]
    if not form and not hits and re.search(r"update|attached|still|follow.up|photo|video|here is|again|附件|照片|还是|进展|请查收", raw):
        hits = _select(prior)
    if form:
        return _result([*hits[:2], "10.1"], "draft" if hits else "review")
    if not hits:
        return _result(["10.4"], "review")
    return _result(hits)
