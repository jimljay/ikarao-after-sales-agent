from __future__ import annotations

import base64
import binascii
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.email_parser import (extract_email_address, extract_external_media_links,
                              extract_order_id_hints, parse_website_form_submission)


class ConversationTurn(BaseModel):
    role: Literal["customer", "support"]
    body: str = Field(min_length=1, max_length=12000)
    sender: str = Field(default="", max_length=320)


class SimulationAttachment(BaseModel):
    filename: str = Field(min_length=1, max_length=180)
    mime_type: Literal["image/png", "image/jpeg", "image/gif", "image/webp", "video/mp4", "video/webm"]
    data_base64: str = Field(min_length=4, max_length=7_000_000, description="文件内容的 Base64；不接受本地路径或下载链接。单个文件最大5MB。")

    def decoded(self) -> dict:
        try:
            data = base64.b64decode(self.data_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("附件不是有效 Base64") from exc
        if not data or len(data) > 5 * 1024 * 1024:
            raise ValueError("附件需为1字节到5MB")
        checks = {"image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
                  "image/jpeg": data.startswith(b"\xff\xd8\xff"),
                  "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
                  "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
                  "video/mp4": data[4:8] == b"ftyp",
                  "video/webm": data.startswith(b"\x1a\x45\xdf\xa3")}
        if not checks[self.mime_type]:
            raise ValueError("附件文件头与 mime_type 不匹配")
        return {"filename": self.filename, "mime_type": self.mime_type, "size": len(data), "bytes": data}


class SimulateTicketRequest(BaseModel):
    mode: Literal["mock", "live"] = Field(default="mock", description="mock 是离线演示；live 调用真实模型，需 x-cron-secret 和模型密钥。")
    sender: str = Field(default="Alex <alex@example.com>", max_length=320)
    subject: str = Field(default="Cannot activate my free 6-month app", max_length=500)
    body: str = Field(min_length=1, max_length=12000, description="最新一封客户邮件正文")
    order_id_hints: list[str] = Field(default_factory=list, max_length=10)
    history: list[ConversationTurn] = Field(default_factory=list, max_length=30, description="之前的对话，按时间排序；最新客户正文填在 body。")
    attachments: list[SimulationAttachment] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def validate_content(self):
        if not self.body.strip():
            raise ValueError("邮件正文不能为空白")
        if sum(item.decoded()["size"] for item in self.attachments) > 10 * 1024 * 1024:
            raise ValueError("附件总大小不得超过10MB")
        if any(len(hint) > 120 for hint in self.order_id_hints):
            raise ValueError("订单号提示过长")
        return self


def build_context(payload: SimulateTicketRequest) -> dict:
    form = parse_website_form_submission(payload.body)
    turns = [{"role": turn.role, "from": turn.sender or turn.role, "date": "history", "body": turn.body}
             for turn in payload.history]
    turns.append({"role": "customer", "from": payload.sender, "date": "now", "body": payload.body})
    all_text = payload.subject + "\n" + "\n".join(turn["body"] for turn in turns)
    return {"thread_id": "dry-run-thread", "latest_message_id": "dry-run-msg", "rfc_message_id": "<dry-run@local>",
            "sender": payload.sender, "sender_email": form.get("customer_email") or extract_email_address(payload.sender),
            "subject": payload.subject, "website_form": form, "turns": turns,
            "order_id_hints": payload.order_id_hints or extract_order_id_hints(all_text),
            "external_media_links": extract_external_media_links(all_text),
            "attachments": [item.decoded() for item in payload.attachments]}


EXAMPLES = {
    "activation": {"summary": "会员激活", "value": {"mode": "mock", "sender": "Alex <alex@example.com>",
        "subject": "Cannot activate my free membership", "body": "My Break X2 asks me to pay when I open the app. How do I activate my free membership?"}},
    "charging": {"summary": "充电问题与多轮对话", "value": {"mode": "mock", "subject": "Microphone charging problem",
        "history": [{"role": "customer", "body": "One microphone does not charge."},
                    {"role": "support", "body": "Please try swapping the two charging slots."}],
        "body": "I swapped both microphones between the slots. The same microphone still does not charge."}},
    "shipping": {"summary": "物流查询", "value": {"mode": "mock", "subject": "Where is my order?",
        "body": "Please check my order 111-2345678-9012345. I have not received it."}},
    "refund": {"summary": "退款转人工", "value": {"mode": "mock", "subject": "Refund request",
        "body": "I would like a full refund and a return label for my speaker."}},
}
