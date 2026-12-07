"""Reviewed writing patterns only. Never learn from messages during drafting."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class Pattern:
    intent: str
    emotion: str
    priority: int
    guidance: str
    # Deliberately opt-in: publishing a pattern requires a reviewed code change.
    approved: bool = False


# Synthetic summaries for review, not quotes, entitlements, or examples of facts.
# Keep these out of the mailbox, model output, and automatic feedback loop.
_PATTERNS = (
    Pattern("software_update", "E1", 1, "先回应版本升级目标，再说明如何验证原问题是否恢复。"),
    Pattern("software_update", "E2", 3, "先承接客户等待的影响，交代可核实的进度，省略重复的操作教程。"),
    Pattern("return_packing", "E1", 2, "把已确认的随寄物、留存物和包装要求放在同一份简短清单中。"),
    Pattern("accessory_purchase", "E1", 2, "先回答能否单购，再补充已核实的适配条件，避免重启已结束的排查。"),
    Pattern("return_status", "E3", 4, "先承认具体的沟通断点，再分别回应首选与备选诉求，不要求客户重述经过。"),
)


def select_support_examples(plan: Mapping[str, object]) -> list[str]:
    """Return at most one approved hint for the same goal and tone.

    No customer text, example metadata, or arbitrary plan fields enter the hint.
    Suppress examples on safety/escalation paths and missing classifications.
    """
    intent = plan.get("intent")
    emotion = plan.get("current_emotion")
    priority = plan.get("priority")
    if (intent in ("safety", "general", "resolved") or type(priority) is not int
            or not 1 <= priority <= 4 or emotion not in ("E1", "E2", "E3")):
        return []
    eligible = (
        item for item in _PATTERNS
        if item.approved is True and item.intent == intent and item.emotion == emotion
        and abs(item.priority - priority) <= 1
    )
    selected = min(eligible, key=lambda item: abs(item.priority - priority), default=None)
    return [selected.guidance] if selected else []
