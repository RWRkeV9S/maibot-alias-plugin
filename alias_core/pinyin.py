"""拼音首字母工具：把「张三」转成 "zs"。

优先用 pypinyin（服务器 venv 已装）；本地或缺失时退回 GBK 码表边界法
（GB2312 一级字库按拼音排序，覆盖绝大多数常用汉字）。
"""

from __future__ import annotations

import re

try:  # pragma: no cover - 取决于运行环境
    from pypinyin import Style, lazy_pinyin

    _HAS_PYPINYIN = True
except Exception:  # pragma: no cover
    _HAS_PYPINYIN = False

# GB2312 一级汉字按拼音排序，各区段起始 GBK 码（经典首字母边界表）
_GBK_BOUNDARIES = (
    ("a", 0xB0A1), ("b", 0xB0C5), ("c", 0xB2C1), ("d", 0xB4EE),
    ("e", 0xB6EA), ("f", 0xB7A2), ("g", 0xB8C1), ("h", 0xB9FE),
    ("j", 0xBBF7), ("k", 0xBFA6), ("l", 0xC0AC), ("m", 0xC2E8),
    ("n", 0xC4C3), ("o", 0xC5B6), ("p", 0xC5BE), ("q", 0xC6DA),
    ("r", 0xC8BB), ("s", 0xC8F6), ("t", 0xCBFA), ("w", 0xCDDA),
    ("x", 0xCEF4), ("y", 0xD1B9), ("z", 0xD4D1),
)

_ALNUM_RE = re.compile(r"[a-z0-9]")


def _gbk_initial(ch: str) -> str:
    try:
        raw = ch.encode("gbk")
    except Exception:
        return ""
    if len(raw) != 2:
        return ""
    code = (raw[0] << 8) | raw[1]
    if code < _GBK_BOUNDARIES[0][1]:
        return ""
    letter = ""
    for init, start in _GBK_BOUNDARIES:
        if code >= start:
            letter = init
        else:
            break
    return letter


def pinyin_initials(text: str) -> str:
    """返回小写拼音首字母串（非中文保留字母数字，其余丢弃）。

    例：张三 -> zs；小明 -> xm；zs -> zs。
    """
    s = (text or "").strip()
    if not s:
        return ""
    out: list[str] = []
    if _HAS_PYPINYIN:
        for item in lazy_pinyin(s, style=Style.FIRST_LETTER):
            for ch in str(item).lower():
                if _ALNUM_RE.match(ch):
                    out.append(ch)
        return "".join(out)
    for ch in s:
        if ch.isascii():
            c = ch.lower()
            if _ALNUM_RE.match(c):
                out.append(c)
        else:
            init = _gbk_initial(ch)
            if init:
                out.append(init)
    return "".join(out)
