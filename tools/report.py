"""从已重建的 alias.db 直接出报告（外号 → 用户名），不重跑 LLM。

用法：
    cd /root/MaiBot
    .venv/bin/python plugins/alias_plugin/tools/report.py \
      --data-dir data/plugins/local.eddy.alias --db data/MaiBot.db
"""
from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
import sys  # noqa: E402
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from alias_core import Store  # noqa: E402


def load_names(db_path: str) -> dict[str, str]:
    names: dict[str, str] = {}
    try:
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        for r in c.execute(
            "SELECT DISTINCT user_id, user_cardname, user_nickname FROM mai_messages "
            "WHERE user_id IS NOT NULL"
        ).fetchall():
            uid = str(r["user_id"])
            name = str(r["user_cardname"] or "") or str(r["user_nickname"] or "") or uid
            names[uid] = name
        c.close()
    except Exception as exc:
        print("读取用户名失败:", exc)
    return names


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/MaiBot.db")
    ap.add_argument("--data-dir", default="data/plugins/local.eddy.alias")
    args = ap.parse_args()

    store = Store(Path(args.data_dir) / "alias.db")
    names = load_names(args.db)
    # 兜底：alias.db 的 group_members 里也有名片/昵称（回灌时 upsert 过），
    # 避免没在 mai_messages 作为发送者出现过的用户显示成裸 QQ。
    for r in store._query("SELECT user_id, card, nickname FROM group_members"):
        uid = str(r["user_id"])
        if uid not in names or names[uid] == uid:
            fallback = str(r["card"] or "") or str(r["nickname"] or "") or uid
            if fallback != uid:
                names[uid] = fallback

    # 按 (surface, scope) 聚合边；一个外号以最高分 anchor 为代表
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    rows = store._query(
        "SELECT e.*, a.surface FROM edges e JOIN aliases a ON a.alias_id=e.alias_id "
        "WHERE e.status IN ('active','pending') ORDER BY e.confidence DESC, e.id"
    )
    for r in rows:
        d = dict(r)
        groups[(d["surface"], d["scope"])].append(d)

    active, pending = [], []
    for (surface, scope), edges in groups.items():
        by_anchor: dict[str, float] = defaultdict(float)
        src_by_anchor: dict[str, list[str]] = defaultdict(list)
        any_active = False
        for e in edges:
            a = e["anchor_user_id"]
            by_anchor[a] += float(e["confidence"])
            src_by_anchor[a].append(e["source"])
            if e["status"] == "active":
                any_active = True
        anchor = max(by_anchor, key=by_anchor.get)
        score = by_anchor[anchor]
        srcs = sorted(set(src_by_anchor[anchor]))
        line = (f"  {surface} → {names.get(anchor, anchor)}  "
                f"[{'/'.join(srcs)}]  {score:.2f}")
        (active if any_active else pending).append(line)

    print(f"=== 已确认 {len(active)} 个 ===")
    for l in active:
        print(l)
    print(f"\n=== 待审阅 {len(pending)} 个 ===")
    for l in pending:
        print(l)

    # 导出文件（用户名，不含 QQ）
    out = Path(args.data_dir) / "LLM重建结果.txt"
    out.write_text(
        "# 别名映射 LLM 判别重建结果（外号 → 用户名）\n\n"
        "## 已确认\n" + "\n".join(active or ["  （无）"]) +
        "\n\n## 待审阅\n" + "\n".join(pending or ["  （无）"]) + "\n",
        encoding="utf-8",
    )
    print(f"\n已导出: {out}")
    store.close()


if __name__ == "__main__":
    main()
