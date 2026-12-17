"""SQLite 存储层：边表、别名、并查集、确认日志、保护名单、外部实体。

所有派生结构（active 边视图、并查集）都可由 confirm_log + edges 重建。
撤销 = 写 revoke 日志 + 改边状态 + 重建并查集。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups(
  group_id TEXT PRIMARY KEY,
  name TEXT,
  cluster_id TEXT,
  member_count INTEGER,
  updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS group_members(
  group_id TEXT, user_id TEXT, card TEXT, nickname TEXT,
  PRIMARY KEY(group_id, user_id)
);
CREATE TABLE IF NOT EXISTS clusters(
  cluster_id TEXT PRIMARY KEY, score REAL, created_at INTEGER
);
CREATE TABLE IF NOT EXISTS aliases(
  alias_id TEXT PRIMARY KEY, surface TEXT, scope TEXT
);
CREATE TABLE IF NOT EXISTS edges(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  alias_id TEXT NOT NULL,
  anchor_user_id TEXT NOT NULL,
  scope TEXT,
  source TEXT NOT NULL,
  confidence REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  evidence TEXT,
  created_at INTEGER,
  valid_from INTEGER,
  valid_to INTEGER
);
CREATE INDEX IF NOT EXISTS idx_edge_alias ON edges(alias_id, status);
CREATE INDEX IF NOT EXISTS idx_edge_anchor ON edges(anchor_user_id, status);
CREATE TABLE IF NOT EXISTS confirm_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op TEXT,
  user_a TEXT,
  user_b TEXT,
  edge_id INTEGER,
  ts INTEGER
);
CREATE TABLE IF NOT EXISTS external_entities(
  surface TEXT PRIMARY KEY, seen_count INTEGER,
  first_seen INTEGER, last_seen INTEGER
);
"""

# 边的状态
PENDING = "pending"
ACTIVE = "active"
REVOKED = "revoked"
SUPERSEDED = "superseded"


class UnionFind:
    """并查集：只装 user_id，表示"同人多号"（文档 §2.3）。"""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        self.parent: dict[str, str] = {}
        for a, b in pairs:
            self.union(a, b)

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:  # 路径压缩
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        # 按字典序定根，保证重建结果稳定
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb
        return True

    def same(self, a: str, b: str) -> bool:
        return self.find(a) == self.find(b)

    def component(self, x: str) -> list[str]:
        """返回与 x 同根（同人多号）的所有 user_id（含 x 自身）。"""
        root = self.find(x)
        return sorted(node for node in self.parent if self.find(node) == root)

    def members(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for node in list(self.parent):
            groups.setdefault(self.find(node), []).append(node)
        for v in groups.values():
            v.sort()
        return groups


class Store:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self._uf: UnionFind | None = None

    # ---------------------------------------------------------------- 基础
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    # ---------------------------------------------------------------- 别名
    def ensure_alias(self, surface: str, scope: str) -> str:
        """返回 alias_id（surface + scope 唯一）。"""
        alias_id = f"{scope}::{surface}"
        self._execute(
            "INSERT OR IGNORE INTO aliases(alias_id, surface, scope) VALUES(?,?,?)",
            (alias_id, surface, scope),
        )
        return alias_id

    # ---------------------------------------------------------------- 边
    def add_edge(
        self,
        alias_id: str,
        anchor: str,
        scope: str,
        source: str,
        confidence: float,
        evidence: dict[str, Any],
    ) -> int:
        """新增一条 pending 边（证据累积的最小单元）。"""
        now = int(time.time())
        cur = self._execute(
            """INSERT INTO edges
               (alias_id, anchor_user_id, scope, source, confidence, status,
                evidence, created_at, valid_from, valid_to)
               VALUES(?,?,?,?,?,?,?,?,?,NULL)""",
            (
                alias_id, anchor, scope, source, float(confidence), PENDING,
                json.dumps(evidence, ensure_ascii=False), now, now,
            ),
        )
        return int(cur.lastrowid)

    def activate_edge(self, edge_id: int) -> None:
        self._execute(
            "UPDATE edges SET status=? WHERE id=?", (ACTIVE, edge_id)
        )

    def set_edge_status(self, edge_id: int, status: str) -> None:
        self._execute("UPDATE edges SET status=? WHERE id=?", (status, edge_id))

    def get_edge(self, edge_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM edges WHERE id=?", (edge_id,))
        return dict(rows[0]) if rows else None

    def edges_for_alias(
        self, surface: str, scope: str, statuses: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        alias_id = f"{scope}::{surface}"
        if statuses:
            marks = ",".join("?" for _ in statuses)
            rows = self._query(
                f"SELECT * FROM edges WHERE alias_id=? AND status IN ({marks}) "
                "ORDER BY confidence DESC, id DESC",
                (alias_id, *statuses),
            )
        else:
            rows = self._query(
                "SELECT * FROM edges WHERE alias_id=? ORDER BY confidence DESC, id DESC",
                (alias_id,),
            )
        return [dict(r) for r in rows]

    def has_active_alias(self, surface: str, scope: str) -> list[dict[str, Any]]:
        return self.edges_for_alias(surface, scope, (ACTIVE,))

    def sources_for_alias(self, surface: str, scope: str, anchor: str) -> list[str]:
        """返回该别名→锚点的证据来源标签列表。

        非 LLM 来源按来源名去重；llm_inferred 按**边**计数（每次独立判别算一票），
        使多次 LLM 判别能满足 confirm_min_sources 的多源确认条件（§9：
        LLM 只投票定值，但多票可累积成案）。返回 list，调用方用 len() 计票、
        用 `in` 判断 manual 这类强来源。
        """
        alias_id = f"{scope}::{surface}"
        rows = self._query(
            "SELECT id, source FROM edges WHERE alias_id=? AND anchor_user_id=? "
            "AND status IN (?,?) ORDER BY id",
            (alias_id, anchor, PENDING, ACTIVE),
        )
        out: list[str] = []
        seen_non_llm: set[str] = set()
        llm_count = 0
        for r in rows:
            src = r["source"]
            if src == "llm_inferred":
                llm_count += 1
                out.append(f"llm_inferred#{llm_count}")
            elif src not in seen_non_llm:
                seen_non_llm.add(src)
                out.append(src)
        return out

    # ---------------------------------------------------------------- 成员/群
    def ensure_group(self, group_id: str, name: str = "") -> None:
        self._execute(
            "INSERT OR IGNORE INTO groups(group_id,name,cluster_id,member_count,updated_at) "
            "VALUES(?,?,NULL,0,?)",
            (group_id, name, int(time.time())),
        )
        if name:
            self._execute(
                "UPDATE groups SET name=?, updated_at=? WHERE group_id=?",
                (name, int(time.time()), group_id),
            )

    def upsert_member(
        self, group_id: str, user_id: str, card: str | None, nickname: str | None
    ) -> None:
        self._execute(
            """INSERT INTO group_members(group_id,user_id,card,nickname)
               VALUES(?,?,?,?)
               ON CONFLICT(group_id,user_id) DO UPDATE SET
                 card=excluded.card, nickname=excluded.nickname""",
            (group_id, user_id, card, nickname),
        )

    def get_card(self, group_id: str, user_id: str) -> str | None:
        rows = self._query(
            "SELECT card FROM group_members WHERE group_id=? AND user_id=?",
            (group_id, user_id),
        )
        return rows[0]["card"] if rows else None

    # ---------------------------------------------------------------- 确认日志/并查集
    def log_union(self, user_a: str, user_b: str, edge_id: int | None = None) -> None:
        self._execute(
            "INSERT INTO confirm_log(op,user_a,user_b,edge_id,ts) VALUES('union',?,?,?,?)",
            (user_a, user_b, edge_id, int(time.time())),
        )
        self._uf = None  # 失效，下次重建

    def log_revoke(self, user_a: str, user_b: str | None, edge_id: int | None) -> None:
        self._execute(
            "INSERT INTO confirm_log(op,user_a,user_b,edge_id,ts) VALUES('revoke',?,?,?,?)",
            (user_a, user_b, edge_id, int(time.time())),
        )
        self._uf = None

    def union_find(self) -> UnionFind:
        if self._uf is None:
            rows = self._query(
                "SELECT user_a,user_b FROM confirm_log "
                "WHERE op='union' AND user_a IS NOT NULL AND user_b IS NOT NULL ORDER BY id"
            )
            self._uf = UnionFind((r["user_a"], r["user_b"]) for r in rows)
        return self._uf

    def rebuild_union_find(self) -> UnionFind:
        self._uf = None
        return self.union_find()

    # ---------------------------------------------------------------- 外号集合（并查集）
    def aliases_for_anchor(self, anchor: str, scope: str | None = None) -> set[str]:
        """该 user_id 名下所有已判定（pending/active）的外号 surface 集合。"""
        sql = (
            "SELECT DISTINCT a.surface FROM edges e JOIN aliases a ON a.alias_id=e.alias_id "
            "WHERE e.anchor_user_id=? AND e.status IN (?,?)"
        )
        params: tuple = (anchor, PENDING, ACTIVE)
        if scope:
            sql += " AND e.scope=?"
            params = (anchor, PENDING, ACTIVE, scope)
        return {r["surface"] for r in self._query(sql, params)}

    def alias_scope_pairs(self, anchor: str) -> list[tuple[str, str]]:
        """该 user_id 名下已判定外号的 (surface, scope) 列表。"""
        rows = self._query(
            "SELECT DISTINCT a.surface, e.scope FROM edges e JOIN aliases a ON a.alias_id=e.alias_id "
            "WHERE e.anchor_user_id=? AND e.status IN (?,?)",
            (anchor, PENDING, ACTIVE),
        )
        return [(r["surface"], r["scope"]) for r in rows]

    def alias_set_for_user(self, anchor: str, scope: str | None = None) -> set[str]:
        """并查集同根的所有 user_id 共享外号集合（同人多号时外号互通）。"""
        out: set[str] = set()
        for uid in self.union_find().component(anchor):
            out |= self.aliases_for_anchor(uid, scope)
        return out

    def has_edge(self, surface: str, scope: str, anchor: str, source: str) -> bool:
        """该 alias→anchor 是否已有指定来源的 pending/active 边（去重用）。"""
        rows = self._query(
            "SELECT 1 FROM edges e JOIN aliases a ON a.alias_id=e.alias_id "
            "WHERE a.surface=? AND e.scope=? AND e.anchor_user_id=? AND e.source=? "
            "AND e.status IN (?,?) LIMIT 1",
            (surface, scope, anchor, source, PENDING, ACTIVE),
        )
        return bool(rows)

    # ---------------------------------------------------------------- 外部实体
    def note_external(self, surface: str) -> int:
        now = int(time.time())
        self._execute(
            """INSERT INTO external_entities(surface,seen_count,first_seen,last_seen)
               VALUES(?,1,?,?)
               ON CONFLICT(surface) DO UPDATE SET
                 seen_count=seen_count+1, last_seen=excluded.last_seen""",
            (surface, now, now),
        )
        rows = self._query(
            "SELECT seen_count FROM external_entities WHERE surface=?", (surface,)
        )
        return int(rows[0]["seen_count"])

    def external_count(self, surface: str) -> int:
        rows = self._query(
            "SELECT seen_count FROM external_entities WHERE surface=?", (surface,)
        )
        return int(rows[0]["seen_count"]) if rows else 0

    # ---------------------------------------------------------------- cluster
    def set_cluster(self, group_id: str, cluster_id: str) -> None:
        self._execute(
            "UPDATE groups SET cluster_id=?, updated_at=? WHERE group_id=?",
            (cluster_id, int(time.time()), group_id),
        )
        self._execute(
            "INSERT OR IGNORE INTO clusters(cluster_id,score,created_at) VALUES(?,0,?)",
            (cluster_id, int(time.time())),
        )

    def get_cluster(self, group_id: str) -> str | None:
        rows = self._query("SELECT cluster_id FROM groups WHERE group_id=?", (group_id,))
        return rows[0]["cluster_id"] if rows else None

    def group_member_ids(self, group_id: str) -> set[str]:
        rows = self._query("SELECT user_id FROM group_members WHERE group_id=?", (group_id,))
        return {r["user_id"] for r in rows}

    def groups_in_cluster(self, cluster_id: str) -> list[str]:
        rows = self._query(
            "SELECT group_id FROM groups WHERE cluster_id=?", (cluster_id,)
        )
        return [r["group_id"] for r in rows]
