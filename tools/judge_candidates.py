"""对干净候选池里的词，抽真实例句 → 批量送 LLM 判断是不是称呼/属于谁。"""
import asyncio
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import jieba
import msgpack

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(PLUGIN)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mine_clean import (DB, GROUP, LIMIT, build_user_dict, clean, decode,
                        text_of)
from src.common.data_models.llm_service_data_models import LLMGenerationOptions
from src.services.llm_service import LLMServiceClient

SYSTEM = """你是群聊外号判别器。判断给定的词在群聊里是不是某个人的外号/昵称/称呼。

不算称呼（判 no）：普通话题词（英语/数据结构/概率论/论文）、骂人（草泥/cnmb）、
口头禅（ok/太贵）、文件类型（图片/PPT）、身份属性、句子残片。
算称呼（判 yes）：明确用来叫某个人的外号/昵称/缩写（如 中加/妈妈/宝宝/小杜/小度/巴崩巴/卫戍）。

输入是候选词 + 它出现的真实例句 + 说话人。
要求：
- 只判这个词本身是不是「对某个人的称呼」，不要因为例句里恰好有话题就判 yes。
- 如果是称呼，owner 填最像的那个人（从 senders 里选一个 QQ 号；无法确定填 "?"）。
- 宁可判 no，也不要把话题词当外号。
输出 JSON：{"results":[{"word":"词","is_alias":true/false,"owner":"QQ号或?","reason":"简短"}]}
只输出 JSON。"""


def load_messages():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    build_user_dict(conn)
    if GROUP:
        rows = conn.execute(
            "SELECT user_id, is_notify, raw_content FROM mai_messages "
            "WHERE is_command=0 AND is_notify=0 AND group_id=? ORDER BY id DESC LIMIT ?",
            (GROUP, LIMIT),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT user_id, is_notify, raw_content FROM mai_messages "
            "WHERE is_command=0 AND is_notify=0 ORDER BY id DESC LIMIT ?",
            (LIMIT,),
        ).fetchall()
    conn.close()
    out = []
    for r in rows:
        segs = decode(r["raw_content"])
        text = clean(text_of(segs))
        if not text:
            continue
        out.append({"sender": str(r["user_id"] or ""), "text": text})
    return out


def collect_candidates(msgs, topn=24):
    """用与 mine_clean 相同的词性加权统计选 top N。"""
    STRONG = {"nr", "eng", "nz", "ns", "nrfg"}
    WEAK = {"n", "nrt"}
    STOP = set("的 了 是 我 你 他 们 这 那 就 都 也 在 有 和 不 没 吧 啊 呢 吗 一个 我们 你们 他们 什么 怎么 可以 时候 现在 今天 明天 大家 这个 那个 自己 还是 但是 因为 所以 然后 真的 感觉 觉得 可能 应该 已经 这样 那样 消息 表情 用户 问题 东西 人 群 有点 事件 日记 谢谢".split())
    score = defaultdict(int)
    for m in msgs:
        for w, flag in jieba.posseg.cut(m["text"]):
            w = w.strip()
            if not w or w in STOP or len(w) < 2 or len(w) > 12:
                continue
            if flag in STRONG:
                score[w] += 3
            elif flag in WEAK:
                score[w] += 1
    top = sorted(score.items(), key=lambda x: -x[1])[:topn]
    return [w for w, _ in top], dict(score)


def build_items(words, msgs, per_word=3):
    """每个候选抽 3 条例句，附说话人。"""
    where = defaultdict(list)
    for m in msgs:
        for w in words:
            if w in m["text"]:
                where[w].append(m)
                break
    items = []
    for w in words:
        examples = where.get(w, [])[:per_word]
        senders = sorted({e["sender"] for e in examples if e["sender"]})
        lines = [f"例句: {e['text'][:90]}" for e in examples]
        items.append({
            "word": w,
            "senders": senders[:4],
            "examples": lines,
        })
    return items


def make_prompt(items):
    blocks = []
    for it in items:
        blocks.append(
            f"[词] {it['word']}\n"
            + "\n".join(it["examples"])
            + f"\n说话人: {it['senders']}"
        )
    return (f"下面是 {len(items)} 个候选词及真实例句。逐词判断是不是某个人的称呼。\n\n"
            + "\n\n".join(blocks)
            + '\n\n只输出 JSON：{"results":[{"word":"词","is_alias":true/false,"owner":"QQ或?","reason":"简短"}]}')


async def main():
    msgs = load_messages()
    words, _ = collect_candidates(msgs)
    items = build_items(words, msgs)
    print(f"候选词 {len(words)} 个，准备判别\n")

    prompt = SYSTEM + "\n\n" + make_prompt(items)
    client = LLMServiceClient(task_name="utils", request_type="alias.judge_clean")
    t0 = time.time()
    resp = await client.generate_response(prompt, options=LLMGenerationOptions(temperature=0.0))
    raw = str(getattr(resp, "response", "") or "")

    from alias_core.llm_judge import _extract_json
    data = _extract_json(raw) or {}
    results = data.get("results", []) if isinstance(data, dict) else []

    print(f"LLM 返回 {len(results)} 条（{int(time.time()-t0)}s）\n")
    yes = [r for r in results if r.get("is_alias")]
    print("=== 判为称呼 ===")
    for r in yes:
        print(f"  {r.get('word'):<10} owner={r.get('owner')}  理由={r.get('reason')}")
    print("\n=== 判为非称呼 ===")
    for r in results:
        if not r.get("is_alias"):
            print(f"  {r.get('word'):<10} 理由={r.get('reason')}")

    out = Path(__file__).resolve().parent / "LLM判别候选结果.txt"
    lines = ["词\t是否称呼\t归属\t理由"]
    for r in results:
        lines.append(f"{r.get('word')}\t{r.get('is_alias')}\t{r.get('owner')}\t{r.get('reason')}")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n已导出 {out}")


if __name__ == "__main__":
    asyncio.run(main())
