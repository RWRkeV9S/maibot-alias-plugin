"""规则抽取层（§11 [1]）——纯代码，不调模型。

规则层只做一件事：抽取「候选 anchor」（被 @ / 被回复的人）+ 消息文本，
交给 LLM 判别称呼（§9）。不再有显式声明正则，也不再有保护名单/泛用称谓拦截。

正文只取 raw_message 里 type=text 的段；@/reply/image 段携带的是格式与指向信息，
不是用户说的话，不能进正文（历史实测会污染统计与判别）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import Settings


@dataclass
class Evidence:
    alias: str
    anchor: str              # user_id
    source: str
    confidence: float
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Candidate:
    """被 @ / 被回复的人，供 LLM 判别其是否被某个词称呼。"""
    anchor: str
    card: str = ""
    nickname: str = ""


@dataclass
class Extracted:
    candidates: list[Candidate] = field(default_factory=list)  # 交给 LLM 的候选 anchor
    text: str = ""                                             # 消息纯文本
    card_change: tuple[str, str] | None = None                 # (user_id, new_card)


# 消息格式占位符 / URL：不是用户说的话，不能进正文（历史实测会污染统计与判别）
_BRACKET_RE = re.compile(r"\[[^\]]{0,120}\]")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)


def clean_text(s: str) -> str:
    """剥掉占位符（[reply]/[image]/[表情包:...]）与 URL，压平空白。"""
    s = _BRACKET_RE.sub(" ", s or "")
    s = _URL_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def text_from_segments(raw: Any) -> str:
    """只取 type=text 的段。@/reply/image 段携带的是格式与指向信息，不是正文。"""
    parts: list[str] = []
    for seg in raw or []:
        if not isinstance(seg, dict) or seg.get("type") != "text":
            continue
        d = seg.get("data")
        t = d.get("text", "") if isinstance(d, dict) else str(d or "")
        if t:
            parts.append(str(t))
    return "".join(parts)


def valid_surface(surface: str, cfg: Settings) -> bool:
    """仅做长度合法性检查（别名表面形式长度范围）。"""
    s = (surface or "").strip()
    return cfg.alias_min_len <= len(s) <= cfg.alias_max_len


def extract_message(msg: dict[str, Any], cfg: Settings) -> Extracted:
    """从 OneBot/宿主给的 message dict 抽取候选 anchor 与文本。"""
    out = Extracted()

    mi = msg.get("message_info") or {}
    ui = mi.get("user_info") or {}
    sender = str(ui.get("user_id") or "")

    raw = msg.get("raw_message") or []
    # 正文只取 text 段（@/reply/image 段是格式与指向信息，不是正文）；
    # 没有段时退回 processed_plain_text，同样要剥占位符/URL。
    text = text_from_segments(raw) or str(msg.get("processed_plain_text") or "")
    text = clean_text(text)
    out.text = text

    # 候选 anchor：被 @ 的人
    for seg in raw:
        if not isinstance(seg, dict) or seg.get("type") != "at":
            continue
        d = seg.get("data")
        d = d if isinstance(d, dict) else {}
        tid = str(d.get("target_user_id") or "")
        if tid and tid != sender:
            out.candidates.append(Candidate(
                anchor=tid,
                card=str(d.get("target_user_cardname") or ""),
                nickname=str(d.get("target_user_nickname") or ""),
            ))

    # 候选 anchor：被回复的人
    reply_sender = ""
    reply_card = ""
    for seg in raw:
        if not isinstance(seg, dict) or seg.get("type") != "reply":
            continue
        d = seg.get("data")
        d = d if isinstance(d, dict) else {}
        reply_sender = str(d.get("target_message_sender_id") or "")
        reply_card = str(d.get("target_message_sender_cardname") or "")
    if not reply_sender and isinstance(msg.get("reply_to"), dict):
        reply_sender = str((msg["reply_to"] or {}).get("target_message_sender_id") or "")
    if reply_sender and reply_sender != sender and reply_sender not in {c.anchor for c in out.candidates}:
        out.candidates.append(Candidate(anchor=reply_sender, card=reply_card))

    return out
