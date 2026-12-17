"""LLM 判别层（§9）：判断文本里哪个词是在称呼/指代某个候选 QQ。

中文里「@后第一个词」不是称呼（可能是骂人/口头禅/句子残片），"我是水象"
也不一定是外号（可能是星座/身份）。因此称呼识别交给模型，规则层只给候选
anchor 与上下文。模型输出结构化票，由 engine 落库；模型**不定案**。

提供两种调用：
  - build_judgment_prompt / parse_judgments   单条消息（插件内实时/命令）
  - build_batch_prompt    / parse_batch_judgments  批量消息（历史回灌，省调用）
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .extract import valid_surface


SYSTEM_PROMPT = """你是群聊指代消解判别器。判断一段聊天里，被 @ 或回复的人，是否被用某个词**称呼/指代**。

严格区分（这些都不算称呼，必须判 no）：
- 骂人/吐槽/口头禅："@A 傻B"、"@A 你又在摸鱼" —— "傻B""摸鱼"不是称呼
- 身份/属性描述："我是水象（星座）"、"我是学生" —— 不是外号
- 句子残片/普通词："额度""余额""今天""这个" —— 不是称呼
- 单纯复述对方说的词、表情、语气词 —— 不是称呼

算称呼的情况（判 yes）：
- 明确用昵称/外号叫对方："@A 小明 你来了" —— "小明"是称呼
- "叫你xxx的"、"xxx（外号）在吗" —— xxx 是称呼
- 群名片/昵称本身就是那个词，且上下文明显在叫这个人

要求：
- alias 必须是原文里真实出现的词，不要造词、不要改写。
- 宁可判 no，也不要把普通词/骂人/残片当外号。
- 只输出 JSON，不要解释、不要 markdown 代码块。"""


@dataclass
class Judgment:
    anchor: str
    alias: str | None
    relation: str
    reason: str = ""
    msg_index: int = -1


def _cand_anchor(c: Any) -> str:
    return str(c["anchor"] if isinstance(c, dict) else getattr(c, "anchor", "") or "")


def _cand_card(c: Any) -> str:
    return str(c.get("card", "") if isinstance(c, dict) else getattr(c, "card", "") or "")


def _cand_nick(c: Any) -> str:
    return str(c.get("nickname", "") if isinstance(c, dict) else getattr(c, "nickname", "") or "")


def build_judgment_prompt(
    text: str,
    candidates: list[Any],
    context_before: list[str] | None = None,
    context_after: list[str] | None = None,
) -> str:
    """构造单条消息的判别 prompt。candidates 支持 dict 或 Candidate 对象。"""
    lines = ["消息:", text]
    if context_before:
        lines.append("前几句: " + " | ".join(context_before[-2:]))
    if context_after:
        lines.append("后几句: " + " | ".join(context_after[:2]))
    cands = [
        {"anchor": _cand_anchor(c), "card": _cand_card(c), "nickname": _cand_nick(c)}
        for c in candidates
    ]
    lines.append("候选被指代的人: " + json.dumps(cands, ensure_ascii=False))
    lines.append("问题: 文本里的哪个词是在称呼/指代候选中的某人？逐人判断，只输出 JSON。")
    return "\n".join(lines)


def build_batch_prompt(items: list[dict[str, Any]]) -> str:
    """批量判别 prompt。items: [{text, candidates, before, after}]。

    一次喂多条消息，要求按 msg_index 输出，历史回灌时把上千次调用压到百次。
    """
    blocks = []
    for i, item in enumerate(items):
        lines = [f"[msg:{i}]"]
        lines.append("文本: " + str(item.get("text", "")))
        before = item.get("before") or []
        after = item.get("after") or []
        if before:
            lines.append("前: " + " | ".join(before[-2:]))
        if after:
            lines.append("后: " + " | ".join(after[:2]))
        cands = [
            {"anchor": _cand_anchor(c), "card": _cand_card(c), "nickname": _cand_nick(c)}
            for c in (item.get("candidates") or [])
        ]
        lines.append("候选: " + json.dumps(cands, ensure_ascii=False))
        blocks.append("\n".join(lines))
    body = "\n\n".join(blocks)
    return (
        f"下面是 {len(items)} 条群聊消息。逐条判断文本里哪个词是在称呼/指代该条候选中的某人。\n\n"
        + body
        + "\n\n对每条消息输出结果。没有称呼就 judgments 填空数组。只输出如下 JSON，不要解释或代码块：\n"
        + '{"results":[{"msg":0,"judgments":[{"anchor":"QQ号","alias":"称呼词","relation":"yes|no","reason":"简述"}]}]}'
    )


def _clean_item(raw: dict[str, Any], valid_anchors: set[str], cfg: Settings,
                msg_index: int = -1) -> Judgment | None:
    anchor = str(raw.get("anchor") or "")
    if anchor not in valid_anchors:
        return None
    alias = str(raw.get("alias") or "").strip() or None
    relation = str(raw.get("relation") or "no").lower()
    if relation == "yes" and alias:
        if not valid_surface(alias, cfg):
            return None
    return Judgment(anchor, alias if relation == "yes" else None,
                    relation, str(raw.get("reason") or ""), msg_index)


def _extract_json(raw: str) -> Any:
    """从模型输出里稳健地取出第一个完整 JSON 对象（支持长批量输出）。"""
    raw = re.sub(r"```(?:json)?", "", raw or "", flags=re.I)
    start = raw.find("{")
    if start < 0:
        return None
    # 逐个 { 尝试按大括号配平截取，跳过前置解释文字里的孤立 {
    while start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(raw[start:i + 1])
                    except Exception:
                        break
        start = raw.find("{", start + 1)
    return None


def parse_judgments(raw: str, valid_anchors: set[str], cfg: Settings) -> list[Judgment]:
    """解析单条判别输出。"""
    data = _extract_json(raw)
    if not isinstance(data, dict):
        return []
    out: list[Judgment] = []
    for item in data.get("judgments", []) or []:
        if not isinstance(item, dict):
            continue
        j = _clean_item(item, valid_anchors, cfg)
        if j is not None:
            out.append(j)
    return out


def parse_batch_judgments(raw: str, valid_by_index: dict[int, set[str]],
                          cfg: Settings) -> list[Judgment]:
    """解析批量判别输出。valid_by_index: {msg_index: 合法 anchor 集合}。"""
    data = _extract_json(raw)
    if not isinstance(data, dict):
        return []
    out: list[Judgment] = []
    for block in data.get("results", []) or []:
        if not isinstance(block, dict):
            continue
        try:
            idx = int(block.get("msg"))
        except (TypeError, ValueError):
            continue
        anchors = valid_by_index.get(idx, set())
        for item in block.get("judgments", []) or []:
            if not isinstance(item, dict):
                continue
            j = _clean_item(item, anchors, cfg, msg_index=idx)
            if j is not None:
                out.append(j)
    return out
