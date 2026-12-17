"""Local review queue. Run with --help for actions."""
import argparse
import datetime
import fcntl
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from check_guardrail_rules import EXPECTED_CASES
from validate_kb import ROOT, parse, sources, source_ids

INBOX = ROOT / "00-inbox"
PENDING = INBOX / "pending-reviews"
LIGHT = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
RISK = re.compile(
    r"危险|安全|起火|着火|冒烟|烧焦|焦味|爆炸|过热|发烫|鼓包|漏液|触电|漏电|短路|烫伤|受伤|"
    r"保修|质保|退款|退费|赔付|赔偿|补偿|退钱|审批红线|推翻核心规则|"
    r"danger|safety|hazard|smoke|smoking|fire|burn|overheat|swollen|swelling|"
    r"explos|electric.?shock|short.?circuit|injur|warrant|refund|compensat|reimburs|payout", re.I)


def conflicts(card, cards):
    result = []
    models = set(card["models"])
    for other in cards:
        if other is card or other["status"] == "archived":
            continue
        shared = models.intersection(other["models"]) or "ALL" in models.union(other["models"])
        if other["id"] == card["id"]:
            result.append("重复 id " + other["id"])
        elif shared and other["title"].strip().casefold() == card["title"].strip().casefold():
            result.append("同机型同标题 " + other["id"])
    return result


def classify_gate_tier(card, body, path, registry, issues, checks_ok):
    tier = card.get("gate_tier", "green")
    reasons = ["声明 " + tier] if "gate_tier" in card else []
    ids = source_ids(card)
    rows = [registry.get(key, {}) for key in ids]
    match = RISK.search(f"{path}\n{card['title']}\n{body}")
    if card["domain"] == "04-policies-and-orders":
        reasons.append("政策与订单")
        tier = "red"
    if match:
        reasons.append("风险词 " + match.group())
        tier = "red"
    if any(row.get("default_gate_tier") == "red" for row in rows):
        reasons.append("红灯来源")
        tier = "red"
    blockers = []
    if card["domain"] != "01-products":
        blockers.append("非产品域")
    if not rows or not all(row.get("category") == "official_public" and
                           row.get("default_gate_tier") == "green" for row in rows):
        blockers.append("缺少 source_id 或来源未全部获官方绿灯授信")
    if re.search(r"排障|故障排查|troubleshoot|排查步骤", card["title"] + body, re.I):
        blockers.append("排障决策")
    if issues:
        blockers.append("存在冲突")
    if not checks_ok:
        blockers.append("全库校验或测试未通过")
    if blockers and tier == "green":
        tier = "yellow"
    if tier == "green":
        reasons.append("产品域、官方绿灯来源、校验和测试通过")
    return tier, "，".join(reasons + blockers)


def transition(path, card, tier, args):
    archive = bool(args.archive)
    status = "archived" if archive else "ready"
    fields = {"status": status, "gate_tier": tier}
    if not archive:
        fields["approved_by"] = "human" if args.approve or args.approve_ids else "ai_auto_gate"
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    newline = "\r\n" if b"\r\n" in raw else "\n"
    head, body = raw.decode("utf-8-sig").split(newline + "---" + newline, 1)
    lines = head.splitlines()
    for key, val in fields.items():
        line = f"{key}: " + json.dumps(val)
        if key in card:
            index = next(i for i, old in enumerate(lines) if old.startswith(key + ":"))
            lines[index] = line
        else:
            lines.append(line)
    content = newline.join(lines + ["---", body])
    if parse(content) != dict(card, **fields):
        raise ValueError("unexpected frontmatter change")
    record = dict(timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  card_id=card["id"], previous_status=card["status"], reviewer=args.reviewer,
                  reason=args.reason, **fields)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(content.encode("utf-8-sig" if bom else "utf-8"))
    try:
        temp.chmod(path.stat().st_mode)
        with (INBOX / "approval_audit.jsonl").open("a+", encoding="utf-8") as log:
            log.seek(0, 2)
            offset = log.tell()
            try:
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
                log.flush()
                temp.replace(path)
            except OSError:
                log.truncate(offset)
                raise
    finally:
        temp.unlink(missing_ok=True)
    (PENDING / (card["id"] + ".md")).unlink(missing_ok=True)
    print(card["id"], "→", status, fields.get("approved_by", ""))


def highlights(body):
    sections = {"要点": []}
    lines = sections["要点"]
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("## "):
            lines = sections.setdefault(line[3:], [])
        elif line and not line.startswith(("#", ">", "[", "```")):
            if line.startswith("|"):
                if re.fullmatch(r"[| :\-]+", line):
                    continue
                line = " · ".join(x.strip() for x in line.strip("|").split("|"))
            line = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", line)
            lines.append(re.sub(r"^(?:- |\d+\. )", "", line))
    for heading, items in sections.items():
        if not items and heading == "要点":
            continue
        yield f"- **{heading}**"
        limit = 8 if heading in ("八项须全部通过", "五条红线", "退换货与费用") else 3
        for item in items[:limit]:
            yield "  - " + item


def consolidate(entries, registry, valid, guards):
    cards = [entry[1] for entry in entries]
    groups = {tier: [] for tier in ("red", "yellow", "green")}
    for path, card, body, _ in entries:
        if card["status"] != "review":
            continue
        rel = path.relative_to(ROOT)
        issues = conflicts(card, cards)
        tier, why = classify_gate_tier(card, body, rel, registry, issues, valid and guards)
        ids = ", ".join(source_ids(card)) or "未登记，原始引用 " + ", ".join(card["source_ref"])
        groups[tier].append("\n".join([
            f"### {card['title']}", "",
            f"- card_id `{card['id']}` · [原卡](../{rel}) · `{rel}`",
            f"- 机型 {'、'.join(card['models'])} ｜ 渠道 {'、'.join(card['channels'])}",
            f"- source_id {ids}", f"- 自动定档 {why}",
            f"- 冲突检查 {'、'.join(issues) or '无重复 ID 或同机型同标题'}", "",
            "**正文核心要点**", "", *highlights(body), "",
            "- [ ] 批准上架 `ready`", "- [ ] 继续留 `review` 挂起", "- [ ] 退回修改", ""]))
    ready = sum(c["status"] == "ready" for c in cards)
    total = sum(map(len, groups.values()))
    replay = f"{EXPECTED_CASES}/{EXPECTED_CASES} 通过" if guards else "失败"
    out = ["# 知识卡集中审批总单", "",
           f"正式生效 ready **{ready}** ｜ 待审批 **{total}** ｜ 🔴 红灯 **{len(groups['red'])}** ｜ 🟡 黄灯 **{len(groups['yellow'])}**",
           "", f"全库校验 {'通过' if valid else '失败'} ｜ {EXPECTED_CASES} 条护栏回归 {replay}",
           "", "按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。", ""]
    for tier, label in (("red", "红灯待审区（高风险）"), ("yellow", "黄灯待审区（中风险）"), ("green", "绿灯待审区")):
        if groups[tier] or tier != "green":
            out.extend([f"## {LIGHT[tier]} {label} · {len(groups[tier])}", "", *groups[tier]])
    out.extend(["## 批量批准", "", "仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。", "",
                "```sh", '/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"', "```", ""])
    INBOX.mkdir(parents=True, exist_ok=True)
    pack = INBOX / "CONSOLIDATED_APPROVAL_PACK.md"
    pack.write_text("\n".join(out), encoding="utf-8")
    print(pack, total, "review")


def checks(archive=False):
    def run(name):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / name)]).returncode == 0
    return run("validate_kb.py"), archive or run("check_guardrail_rules.py")


def load_entries():
    entries = []
    for path in sorted(ROOT.glob("0[1-6]-*/**/*.md")):
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        card = parse(text)
        if not re.fullmatch(r"[\w.-]+", card["id"]):
            raise ValueError("unsafe card id")
        entries.append((path, card, "\n".join(text.splitlines()[text.splitlines().index("---", 1)+1:]), raw))
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("scan", "auto-promote-green", "consolidate"):
        group.add_argument("--" + flag, action="store_true")
    group.add_argument("--approve")
    group.add_argument("--approve-ids")
    group.add_argument("--archive")
    parser.add_argument("--reviewer")
    parser.add_argument("--reason")
    args = parser.parse_args()
    if args.approve is not None and not (args.approve.strip() and (args.reviewer or "").strip()):
        parser.error("--approve requires card_id and --reviewer")
    if args.archive is not None and not (args.archive.strip() and (args.reason or "").strip()):
        parser.error("--archive requires card_id and --reason")
    target = args.approve or args.archive
    targets = {target} if target else set()
    if args.approve_ids is not None:
        ids = [cid.strip() for cid in args.approve_ids.split(",")]
        targets = set(ids)
        if "" in targets or len(ids) != len(targets) or not (args.reviewer or "").strip():
            parser.error("--approve-ids requires unique nonempty IDs and --reviewer")
    registry = sources()
    entries = load_entries()
    cards = [entry[1] for entry in entries]
    library, guards = checks(args.archive)
    valid = library and guards
    if args.consolidate:
        consolidate(entries, registry, library, guards)
        return int(not valid)
    if args.approve_ids and not targets <= {c["id"] for c in cards if c["status"] == "review"}:
        parser.error("unknown or non-review card id")
    passed = valid
    if not targets and valid:
        passed = subprocess.run([sys.executable, "-m", "unittest", "discover",
                                 "-s", str(ROOT / "tests")]).returncode == 0
    if targets and (not valid or not targets <= {c["id"] for c in cards}):
        parser.error("invalid library or unknown card id")
    PENDING.mkdir(parents=True, exist_ok=True)
    for path, card, body, raw in entries:
        cid = card["id"]
        if targets and cid not in targets:
            continue
        if card["status"] != "review" and not (args.archive and card["status"] == "ready"):
            if targets:
                parser.error("invalid current status")
            continue
        issues = conflicts(card, cards)
        rel = path.relative_to(ROOT)
        tier, why = classify_gate_tier(card, body, rel, registry, issues, passed)
        summary = f"{LIGHT[tier]} {tier} {cid}｜{why}｜冲突检查：{', '.join(issues) or '无'}"
        print(summary)
        if targets or (args.auto_promote_green and tier == "green"):
            if path.read_bytes() != raw:
                raise ValueError("card changed during checks")
            transition(path, card, tier, args)
        else:
            if tier != "green":
                print("需人工审批")
            note = (f"# 待审知识变更单 · {card['title']}\n\n{summary}\n\n"
                    f"卡片：{rel}\n\n来源：{', '.join(source_ids(card) or card['source_ref'])}\n\n"
                    "请核对原文、适用机型与冲突，确认后再上架。\n")
            (PENDING / (cid + ".md")).write_text(note, encoding="utf-8")
    if args.approve_ids:
        library, guards = checks()
        consolidate(load_entries(), registry, library, guards)
        passed = library and guards
    return int(not passed)


if __name__ == "__main__":
    try:
        with open(__file__, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(str(error))
