"""从 MaiBot 历史库回灌别名映射（LLM 判别范式，服务器上直接跑）。

读取 data/MaiBot.db 的 mai_messages，构造与实时事件一致的 message dict。
规则层只抽「候选 anchor + 文本」，称呼由 LLM 判别（§9），模型只投票不定案。
历史回灌走批量判别：把多条消息拼一次 LLM 调用，避免上千次请求。

用法：
    cd /root/MaiBot
    .venv/bin/python plugins/alias_plugin/tools/backfill_from_db.py \
        --db data/MaiBot.db \
        --data-dir data/plugins/local.eddy.alias \
        --limit 3000 --group <群号> --clear
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import msgpack
import sqlite3

PLUGIN_DIR = Path(__file__).resolve().parents[1]
MAIBOT_ROOT = Path(__file__).resolve().parents[3]
for p in (str(PLUGIN_DIR), str(MAIBOT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from alias_core import Engine, Judgment, Settings, Store  # noqa: E402
from alias_core.extract import extract_message  # noqa: E402
from alias_core.llm_judge import (  # noqa: E402
    SYSTEM_PROMPT, build_batch_prompt, parse_batch_judgments,
)

BATCH_SIZE = 8
PROGRESS_LOG = Path("/tmp/alias_rebuild_progress.log")


def plog(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with PROGRESS_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def decode_segments(blob) -> list[dict]:
    if not blob:
        return []
    try:
        obj = msgpack.unpackb(blob, raw=False)
    except Exception:
        return []
    return obj if isinstance(obj, list) else []


def row_to_message(row: sqlite3.Row) -> dict:
    segs = decode_segments(row["raw_content"])
    return {
        "message_info": {
            "user_info": {
                "user_id": str(row["user_id"] or ""),
                "user_nickname": str(row["user_nickname"] or ""),
                "user_cardname": str(row["user_cardname"] or "") or None,
            },
            "group_info": {
                "group_id": str(row["group_id"] or ""),
                "group_name": str(row["group_name"] or ""),
            },
        },
        "raw_message": segs,
        "processed_plain_text": str(row["processed_plain_text"] or ""),
        "is_command": bool(row["is_command"]),
        "reply_to": row["reply_to"],
    }


async def llm_judge_items(items: list[dict], cfg: Settings) -> dict[int, list[Judgment]]:
    """把待判别消息分批喂给 LLM，返回 {消息全局下标: [Judgment]}。"""
    from src.common.data_models.llm_service_data_models import LLMGenerationOptions
    from src.services.llm_service import LLMServiceClient

    client = LLMServiceClient(task_name="utils", request_type="alias.judge")
    result: dict[int, list[Judgment]] = {}
    total_batches = (len(items) + BATCH_SIZE - 1) // BATCH_SIZE
    t0 = time.time()
    plog(f"开始 LLM 判别：{len(items)} 条 / {total_batches} 批（每批 {BATCH_SIZE}）")
    for b in range(total_batches):
        chunk = items[b * BATCH_SIZE:(b + 1) * BATCH_SIZE]
        prompt = SYSTEM_PROMPT + "\n\n" + build_batch_prompt(chunk)
        valid_by_index = {
            i: {str(c["anchor"]) for c in it["candidates"]}
            for i, it in enumerate(chunk)
        }
        raw = ""
        try:
            resp = await asyncio.wait_for(
                client.generate_response(
                    prompt, options=LLMGenerationOptions(temperature=0.0),
                ),
                timeout=90,
            )
            raw = str(getattr(resp, "response", "") or "")
        except asyncio.TimeoutError:
            plog(f"  [timeout] 第 {b + 1}/{total_batches} 批超时(90s)，跳过")
            continue
        except Exception as exc:
            plog(f"  [warn] 第 {b + 1}/{total_batches} 批 LLM 调用失败: {exc}")
            continue
        parsed = parse_batch_judgments(raw, valid_by_index, cfg)
        yes = 0
        for j in parsed:
            if j.relation == "yes" and j.alias:
                gidx = chunk[j.msg_index]["gidx"]
                result.setdefault(gidx, []).append(j)
                yes += 1
        plog(f"  批次 {b + 1}/{total_batches}: {len(chunk)} 条 → {yes} 票 "
             f"（累计 {len(result)} 命中，{int(time.time() - t0)}s）")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/MaiBot.db")
    ap.add_argument("--data-dir", default="data/plugins/local.eddy.alias")
    ap.add_argument("--limit", type=int, default=3000)
    ap.add_argument("--group", default="", help="只回灌指定群号，留空=全部群")
    ap.add_argument("--clear", action="store_true", help="先清空 alias.db 从零学")
    ap.add_argument("--no-llm", action="store_true", help="跳过 LLM（仅规则强声明，调试用）")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print("找不到历史库:", db_path)
        return

    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    alias_db = data_dir / "alias.db"
    if args.clear and alias_db.exists():
        alias_db.unlink()
        print("已清空 alias.db")

    store = Store(alias_db)
    engine = Engine(store, Settings())
    cfg = engine.cfg

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    if args.group:
        rows = conn.execute(
            "SELECT * FROM mai_messages WHERE group_id=? AND is_command=0 AND is_notify=0 "
            "ORDER BY id DESC LIMIT ?", (args.group, args.limit)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM mai_messages WHERE is_command=0 AND is_notify=0 "
            "ORDER BY id DESC LIMIT ?", (args.limit,)
        ).fetchall()
    conn.close()
    rows = list(reversed(rows))  # 时间正序

    messages = [row_to_message(r) for r in rows]
    messages = [m for m in messages if m["message_info"]["group_info"]["group_id"]]

    texts = [str(m.get("processed_plain_text") or "") for m in messages]
    judge_items: list[dict] = []
    for idx, m in enumerate(messages):
        mi = m.get("message_info") or {}
        gi = mi.get("group_info") or {}
        gid = str(gi.get("group_id") or args.group or "")
        if not gid or bool(m.get("is_command")):
            continue
        ex = extract_message(m, cfg)
        if ex.candidates and ex.text:
            judge_items.append({
                "gidx": idx,
                "text": ex.text,
                "candidates": [{"anchor": c.anchor, "card": c.card, "nickname": c.nickname}
                               for c in ex.candidates],
                "before": [t for t in texts[max(0, idx - 2):idx] if t],
                "after": [t for t in texts[idx + 1:idx + 3] if t],
            })

    print(f"历史 {len(messages)} 条，其中 {len(judge_items)} 条有候选需 LLM 判别。")
    by_gidx: dict[int, list[Judgment]] = {}
    if judge_items and not args.no_llm:
        by_gidx = asyncio.run(llm_judge_items(judge_items, cfg))

    # 让 ingest_history 的同步 judge 回调按消息命中取票
    def judge(text, candidates, ctx_before, ctx_after):
        # 用 (文本, anchor 集合) 反查 gidx：候选顺序与 judge_items 一致，
        # ingest_history 也按同样顺序逐条调用，这里用游标推进。
        nonlocal cursor
        if cursor < len(judge_items):
            item = judge_items[cursor]
            cursor += 1
            return by_gidx.get(item["gidx"], [])
        return []
    cursor = 0

    stat = engine.ingest_history(messages, group_id=args.group, decide_each=False, judge=judge)
    print(f"回灌完成：读取 {len(rows)} 条，处理 {stat['processed']} 条，"
          f"跳过 {stat['skipped']} 条，LLM 调用 {stat['llm_calls']} 次，"
          f"涉及 {len(stat['aliases_touched'])} 个候选外号")

    # 用户名字典（QQ → 群名片/昵称），展示时不给裸 QQ
    uid_names: dict[str, str] = {}
    try:
        c2 = sqlite3.connect(str(db_path))
        c2.row_factory = sqlite3.Row
        for r in c2.execute(
            "SELECT DISTINCT user_id, user_cardname, user_nickname FROM mai_messages "
            "WHERE user_id IS NOT NULL"
        ).fetchall():
            uid_names[str(r["user_id"])] = (
                str(r["user_cardname"] or "") or str(r["user_nickname"] or "") or str(r["user_id"])
            )
        c2.close()
    except Exception:
        pass

    def uname(uid: str) -> str:
        return uid_names.get(uid, uid)

    active, pending, conflict = [], [], []
    # 新范式：别名来自 LLM 票（已落库 edges），scope 必须从 edges 反查，
    # 不能再用规则的 evidences（那只在强声明时有值，LLM 识别的别名会全被跳过）。
    alias_scopes: dict[str, str] = {}
    for r in store._query(
        "SELECT a.surface, e.scope FROM edges e JOIN aliases a ON a.alias_id=e.alias_id "
        "WHERE e.status IN ('active','pending')"
    ):
        alias_scopes.setdefault(r["surface"], r["scope"])
    for alias in stat["aliases_touched"]:
        scope = alias_scopes.get(alias, "")
        if not scope:
            continue
        d = engine.decide(alias, scope, scope)
        if d.status == "active" and d.anchor:
            active.append(d)
        elif d.status == "conflict":
            conflict.append(d)
        elif d.anchor:
            pending.append(d)

    print(f"\n=== 已确认 {len(active)} 个 ===")
    for d in active:
        print(f"  {d.alias} → {uname(d.anchor or '')}  [{', '.join(d.sources)}]  {d.score:.2f}")
    print(f"\n=== 冲突挂起 {len(conflict)} 个 ===")
    for d in conflict[:30]:
        print(f"  {d.alias}  score={d.score:.2f}  {d.note}")
    print(f"\n=== 待审阅 {len(pending)} 个 ===")
    for d in pending:
        print(f"  {d.alias} → {uname(d.anchor or '')}  [{', '.join(d.sources)}]  {d.score:.2f}")

    store.close()


if __name__ == "__main__":
    main()
