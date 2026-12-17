"""干净候选挖掘：从真实历史里挖出「可能是称呼」的候选词。

五层清洗（对应查出的五个噪声来源）：
  1. 剔除系统事件（is_notify=1：表情回应/禁言/戳一戳）
  2. 只取 raw_message 里 type=text 的段；@/reply/image 段跳过
     —— @ 段只做 anchor 标识，绝不进候选词
  3. 剥掉残留占位符 [xxx]
  4. 用群成员名片/昵称自动构建用户词典，保护复合称呼不被 jieba 切碎
  5. 剥 URL / 文件链接元数据

输出：候选词 + 词性加权分 + 出现次数 + 呼语次数（呼语额外加分）。
分数只用于召回排序，不直接定案。
"""
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

import jieba
import jieba.posseg as pseg
import msgpack

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(PLUGIN)):
    if p not in sys.path:
        sys.path.insert(0, p)


DB = os.environ.get("MAIBOT_DB", "data/MaiBot.db")
GROUP = os.environ.get("ALIAS_GROUP", "")
LIMIT = int(os.environ.get("ALIAS_LIMIT", "2500"))
VOC_BONUS = 2          # 每次呼语额外加分

STRONG = {"nr", "eng", "nz", "ns", "nrfg"}
WEAK = {"n", "nrt"}
STOP = set("的 了 是 我 你 他 们 这 那 就 都 也 在 有 和 不 没 吧 啊 呢 吗 一个 我们 你们 他们 什么 怎么 可以 时候 现在 今天 明天 大家 这个 那个 自己 还是 但是 因为 所以 然后 真的 感觉 觉得 可能 应该 已经 这样 那样 消息 表情 用户 问题 东西 人 群 有点 事件 日记 谢谢  Rights".split())
BRACKET_RE = re.compile(r"\[[^\]]{0,120}\]")
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
FILE_META_RE = re.compile(r"大小:\s*\d+|,\s*链接:|\.docx|\.pdf|\.mp4|\.png|\.jpg")
CLAUSE_RE = re.compile(r"[，。！？、,.!?\n~～…；;]+")
VOC_NEXT = {"你", "您", "你们", "你好", "在吗", "在不在", "在么"}
CALL_PREV = {"叫", "喊", "称呼", "名叫", "叫做", "外号", "昵称"}


def is_vocative(tokens, i, names=None):
    """呼语：分句开头 + 后跟 你/您/你们/在吗，或前接称呼动词；
    独立成句时只认群名片/昵称里的词（否则 ok/awmc/cnmb 这类独词消息全是噪声）。"""
    w, flag = tokens[i]
    if not (flag in STRONG or flag in WEAK):
        return False
    n = len(tokens)
    nxt = tokens[i + 1][0] if i + 1 < n else ""
    prv = tokens[i - 1][0] if i > 0 else ""
    if i == 0 and nxt in VOC_NEXT:
        return True
    if prv in CALL_PREV:
        return True
    standalone = n == 1 or (n <= 2 and all(t[0] == w or t[1] in ("y", "e", "o") for t in tokens))
    if standalone and names and w in names:
        return True
    return False


def decode(blob):
    if not blob:
        return []
    try:
        obj = msgpack.unpackb(blob, raw=False)
    except Exception:
        return []
    return obj if isinstance(obj, list) else []


def text_of(segs):
    """第 2 层：只取 type=text 的段，@/reply/image 段一律跳过。"""
    parts = []
    for s in segs:
        if not isinstance(s, dict) or s.get("type") != "text":
            continue
        d = s.get("data")
        t = d.get("text", "") if isinstance(d, dict) else str(d or "")
        if t:
            parts.append(str(t))
    return " ".join(parts)


def anchors_of(segs, sender):
    """@ 段只提取被指向的 QQ（anchor），名字不进候选池。"""
    out = set()
    for s in segs:
        if not isinstance(s, dict) or s.get("type") != "at":
            continue
        d = s.get("data")
        d = d if isinstance(d, dict) else {}
        tid = str(d.get("target_user_id") or "")
        if tid and tid != sender:
            out.add(tid)
    return out


def clean(text):
    """第 3 层：剥残留占位符 + 第 5 层：剥 URL/文件元数据。"""
    t = BRACKET_RE.sub(" ", text or "")
    t = URL_RE.sub(" ", t)
    t = FILE_META_RE.sub(" ", t)
    return t.strip()


def build_user_dict(conn):
    """第 4 层：从群成员名片/昵称自动建用户词典，保护复合称呼。"""
    names = set()
    for r in conn.execute("SELECT user_cardname, user_nickname FROM mai_messages "
                          "WHERE user_id IS NOT NULL LIMIT 5000"):
        for v in (r["user_cardname"], r["user_nickname"]):
            v = str(v or "").strip()
            if 2 <= len(v) <= 10 and not re.search(r"[\s\[\]【】（）()|/：:]", v):
                names.add(v)
    for n in names:
        jieba.add_word(n, freq=1000, tag="nr")
    return names


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    dict_names = build_user_dict(conn)
    if GROUP:
        rows = conn.execute(
            "SELECT user_id, is_notify, raw_content, processed_plain_text FROM mai_messages "
            "WHERE is_command=0 AND group_id=? ORDER BY id DESC LIMIT ?",
            (GROUP, LIMIT),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT user_id, is_notify, raw_content, processed_plain_text FROM mai_messages "
            "WHERE is_command=0 ORDER BY id DESC LIMIT ?",
            (LIMIT,),
        ).fetchall()
    conn.close()

    score = Counter()
    freq = Counter()
    voc = Counter()
    n_human = n_event = n_empty = 0

    for r in rows:
        if r["is_notify"] == 1:          # 第 1 层：系统事件
            n_event += 1
            continue
        segs = decode(r["raw_content"])
        text = clean(text_of(segs))
        if not text or len(text) > 300:
            n_empty += 1
            continue
        n_human += 1
        for clause in CLAUSE_RE.split(text):
            clause = clause.strip()
            if not clause:
                continue
            tokens = [(w.strip(), f) for w, f in pseg.cut(clause) if w.strip()]
            for i, (w, f) in enumerate(tokens):
                if not w or w in STOP or len(w) < 2 or len(w) > 12:
                    continue
                if f in STRONG:
                    score[w] += 3
                elif f in WEAK:
                    score[w] += 1
                else:
                    continue
                freq[w] += 1
                if is_vocative(tokens, i, dict_names):
                    voc[w] += 1
                    score[w] += VOC_BONUS

    print(f"用户词典自动收录 {len(dict_names)} 个名片/昵称")
    print(f"真人消息 {n_human}，系统事件剔除 {n_event}，空文本 {n_empty}\n")
    print("=== 干净候选 Top 30（分数 / 次数 / 呼语）===")
    for i, (w, s) in enumerate(score.most_common(30), 1):
        print(f"{i:2}. {w:<14} {s:4} / {freq[w]:3} / 呼语{voc[w]}")

    out = Path(__file__).resolve().parent / "干净候选池.txt"
    lines = [f"群 {GROUP or '全部'}｜真人消息 {n_human}｜系统事件剔除 {n_event}｜用户词典 {len(dict_names)}",
             "", "词\t分数\t出现次数\t呼语次数"]
    for w, s in score.most_common(80):
        lines.append(f"{w}\t{s}\t{freq[w]}\t{voc[w]}")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n已导出 {out}")


if __name__ == "__main__":
    main()
