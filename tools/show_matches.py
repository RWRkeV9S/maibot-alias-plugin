"""查看别名映射当前匹配结果（运维脚本）。

用法：
    cd /root/MaiBot
    .venv/bin/python plugins/alias_plugin/tools/show_matches.py \
        --data-dir data/plugins/local.eddy.alias [--top 30] [--alias 外号]
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/plugins/local.eddy.alias")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--alias", default="", help="只看某个外号")
    ap.add_argument("--group", default="", help="只看某个群 scope")
    ap.add_argument("--history-db", default="data/MaiBot.db",
                    help="MaiBot.db 路径，用于把 QQ 号反查成用户名")
    args = ap.parse_args()

    db = Path(args.data_dir) / "alias.db"
    if not db.exists():
        print("找不到", db)
        return
    conn = sqlite3.connect(str(db))

    # user_id -> 用户名（优先群名片，其次昵称），从历史库反查
    names: dict[str, str] = {}
    hist_path = Path(args.history_db)
    if hist_path.exists():
        h = sqlite3.connect(str(hist_path))
        try:
            for uid, card, nick in h.execute(
                """SELECT user_id,
                          MAX(CASE WHEN user_cardname IS NOT NULL AND user_cardname!=''
                                   THEN user_cardname END) AS card,
                          MAX(user_nickname) AS nick
                   FROM mai_messages GROUP BY user_id"""
            ):
                names[str(uid)] = str(card or nick or uid)
        except Exception:
            pass
        h.close()

    def uname(uid: str) -> str:
        return names.get(str(uid), str(uid))

    print("=" * 60)
    print("边状态统计")
    for status, n in conn.execute("SELECT status, COUNT(*) FROM edges GROUP BY status"):
        print(f"  {status:12} {n}")

    print("\n" + "=" * 60)
    print("已确认（active）")
    sql = """SELECT a.surface, e.anchor_user_id, e.source, ROUND(e.confidence,2)
             FROM edges e JOIN aliases a ON a.alias_id=e.alias_id
             WHERE e.status='active' """
    params: list = []
    if args.alias:
        sql += " AND a.surface=?"
        params.append(args.alias)
    if args.group:
        sql += " AND e.scope=?"
        params.append(args.group)
    sql += " ORDER BY e.confidence DESC"
    rows = list(conn.execute(sql, params))
    if rows:
        for surface, anchor, source, conf in rows:
            print(f"  {surface}  →  {uname(anchor)}   [{source}] {conf}")
    else:
        print("  （无）")

    print("\n" + "=" * 60)
    print("同人多号（并查集 union 日志）")
    unions = list(conn.execute(
        "SELECT user_a, user_b FROM confirm_log WHERE op='union'"
    ))
    if unions:
        for a, b in unions:
            print(f"  {uname(a)}  ==  {uname(b)}")
    else:
        print("  （无）")

    print("\n" + "=" * 60)
    print(f"待审阅 / 候选（pending，按聚合分数 Top {args.top}）")
    sql = """SELECT a.surface, e.anchor_user_id, e.scope,
                    ROUND(SUM(e.confidence),2) AS score,
                    COUNT(DISTINCT e.source) AS src_n,
                    GROUP_CONCAT(DISTINCT e.source)
             FROM edges e JOIN aliases a ON a.alias_id=e.alias_id
             WHERE e.status='pending' """
    params = []
    if args.alias:
        sql += " AND a.surface=?"
        params.append(args.alias)
    if args.group:
        sql += " AND e.scope=?"
        params.append(args.group)
    sql += """ GROUP BY e.alias_id, e.anchor_user_id
              ORDER BY score DESC LIMIT ?"""
    params.append(args.top)
    rows = list(conn.execute(sql, params))
    if rows:
        for surface, anchor, scope, score, src_n, sources in rows:
            print(f"  {surface:14} → {uname(anchor):14} 分数 {score:5} 来源{src_n} [{sources}]")
    else:
        print("  （无）")

    print("\n" + "=" * 60)
    print("冲突挂起 / 名片冒用事件")
    col = [r[1] for r in conn.execute("PRAGMA table_info(edges)")]
    if "evidence" in col:
        rows = list(conn.execute(
            """SELECT a.surface, e.anchor_user_id, e.evidence
               FROM edges e JOIN aliases a ON a.alias_id=e.alias_id
               WHERE e.source='card_collision' LIMIT 20"""
        ))
        if rows:
            for surface, anchor, ev in rows:
                print(f"  {surface} 名片冒用 → {anchor}  {ev}")
        else:
            print("  （无）")
    conn.close()


if __name__ == "__main__":
    main()
