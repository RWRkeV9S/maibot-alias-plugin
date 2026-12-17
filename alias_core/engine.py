"""别名映射引擎（文档 §4~§10 的核心）。

原则：结构化证据累积投票定案；LLM 只加一票不写 active；别名进边表、QQ 进并查集；
名片自称低权重且撞已确认他称时拦截；本地优先、跨群只放大先验；全链路可撤销可审计。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from .config import Settings, Weights
from .extract import Evidence, Extracted, extract_message, valid_surface
from .pinyin import pinyin_initials
from .store import (
    ACTIVE, PENDING, REVOKED, SUPERSEDED, Store,
)


@dataclass
class Decision:
    alias: str
    anchor: str | None
    score: float
    sources: list[str]
    status: str            # pending | active | conflict | external
    note: str = ""
    edge_ids: list[int] | None = None


class Engine:
    def __init__(self, store: Store, settings: Settings | None = None) -> None:
        self.store = store
        self.cfg = settings or Settings()
        self.w: Weights = self.cfg.weights

    # ---------------------------------------------------------------- 证据写入
    # 弱结构信号：只能印证"已知称呼"，不能凭空造别名。
    # 否则从 "@某人 + 任意文本" 抓词会把整句话当成外号（历史回灌实测证实）。
    WEAK_SOURCES = {"at_cooccur", "reply_chain"}
    STRONG_SOURCES = {"manual", "card_history"}

    # 句子特征词：命中则几乎肯定不是外号（中文聊天口语高频词）
    _NOT_ALIAS_HINTS = (
        "吗", "呢", "吧", "啊", "呀", "嘛", "了", "的", "是", "不", "没", "我", "你", "他",
        "啥", "怎么", "为什么", "咋", "知道", "觉得", "觉得", "这个", "那个", "不是", "就是",
        "可以", "应该", "可能", "还是", "但是", "因为", "所以", "然后", "现在", "今天", "明天",
    )

    def _clean_alias(self, alias: str) -> bool:
        """自动来源候选必须像称呼：短（<=8字）、无句子特征。manual 不受限。"""
        if len(alias) > 8:
            return False
        for hint in self._NOT_ALIAS_HINTS:
            if hint in alias:
                return False
        return True

    def add_evidence(self, ev: Evidence, scope: str) -> int | None:
        """写入一条 pending 证据边（§4 [2]）。只做长度校验，不再拦截保护名单/泛用称谓。"""
        if not valid_surface(ev.alias, self.cfg):
            return None
        # 外部实体防误连：未解析串反复出现后，指向群成员的边要求更高门槛
        if self.store.external_count(ev.alias) >= self.cfg.external_entity_min_seen:
            return None
        # 旧规则弱来源仍走字符黑名单，杜绝把整句话抓成外号；
        # llm_inferred 已由模型 + parse_judgments 做语义过滤，不再用字符黑名单误杀
        # 合法昵称（如含「我/他/不」等字的称呼）。manual 人工绑定完全放行。
        if ev.source in self.WEAK_SOURCES and not self._clean_alias(ev.alias):
            return None
        alias_id = self.store.ensure_alias(ev.alias, scope)
        eid = self.store.add_edge(
            alias_id, ev.anchor, scope, ev.source, ev.confidence,
            {"alias": ev.alias, **ev.detail},
        )
        # 拼音首字母加权：新判定外号与它的缩写互相提权
        if ev.source != "pinyin_init":
            self._boost_pinyin(ev.alias, ev.anchor, scope)
        return eid

    def _boost_pinyin(self, alias: str, anchor: str, scope: str) -> list[int]:
        """用并查集维护的外号集合做拼音首字母加权。

        例：张三 已被判为该用户外号 → 候选 zs 加一条 pinyin_init 边
        （权重 weights.pinyin_init=0.50）；反向同理（zs 先到、后判出张三）。
        同人多号经并查集合并后外号集合互通。
        """
        added: list[int] = []
        if not alias or not anchor or not scope:
            return added
        low = alias.lower()
        init = pinyin_initials(alias)
        existing = self.store.alias_set_for_user(anchor, scope)
        targets: list[tuple[str, str]] = []  # (要加权的缩写, 依据的已知外号)
        for s in existing:
            if s == alias:
                continue
            s_low = s.lower()
            s_init = pinyin_initials(s)
            # 情况 A：alias 本身是已有外号 s 的拼音首字母缩写
            if len(s_init) >= 2 and low == s_init and low != s_low:
                targets.append((alias, s))
            # 情况 B：已有外号 s 是 alias 的拼音首字母缩写
            if len(init) >= 2 and s_low == init and low != s_low:
                targets.append((s, alias))
        for target, basis in targets:
            if self.store.has_edge(target, scope, anchor, "pinyin_init"):
                continue
            alias_id = self.store.ensure_alias(target, scope)
            eid = self.store.add_edge(
                alias_id, anchor, scope, "pinyin_init", self.w.pinyin_init,
                {"alias": target, "kind": "pinyin_initials", "basis": basis},
            )
            added.append(eid)
        return added

    def add_llm_vote(self, alias: str, anchor: str, scope: str, confidence: float,
                     reason: str = "") -> int | None:
        """模型票（§9）：llm_unit * confidence。anchor 必须是规则层给出的候选
        （由 apply_judgments 的 valid_anchors 保证）；称呼词本身由模型从文本里识别。
        票本身不直接 active，仍需累积到确认阈值。
        """
        ev = Evidence(
            alias=alias, anchor=anchor, source="llm_inferred",
            confidence=self.w.llm_unit * max(0.0, min(1.0, confidence)),
            detail={"reason": reason},
        )
        return self.add_evidence(ev, scope)

    # ---------------------------------------------------------------- 名片冲突（§6）
    def add_card_candidate(self, group_id: str, user_id: str, new_card: str,
                           scope: str | None = None) -> str:
        """名片变更候选。核心：撞已确认他称 → 拦截并记 card_collision。"""
        scope = scope or group_id
        card = (new_card or "").strip()
        if not card:
            return "empty"

        active = self.store.has_active_alias(card, scope)
        if active:
            anchors = {e["anchor_user_id"] for e in active}
            if user_id not in anchors:
                # 已确认他称属于别人 → 拦截，记 card_collision
                alias_id = self.store.ensure_alias(card, scope)
                self.store.add_edge(
                    alias_id, user_id, scope, "card_collision", 0.0,
                    {"kind": "card_collision", "card": card,
                     "confirmed_anchors": sorted(anchors)},
                )
                return "blocked_collision"
            # 自己的 active 别名，名片印证：给自己的边加一条弱结构证据
            self.add_evidence(Evidence(
                alias=card, anchor=user_id, source="card_history",
                confidence=self.w.card_history,
                detail={"kind": "self_confirm", "group": group_id},
            ), scope)
            return "self_confirm"

        self.add_evidence(Evidence(
            alias=card, anchor=user_id, source="card_history",
            confidence=self.w.card_history,
            detail={"kind": "card_change", "group": group_id},
        ), scope)
        return "pending"

    # ---------------------------------------------------------------- 聚合判定（§3/§4）
    def score_alias(self, surface: str, scope: str) -> dict[str, float]:
        """按 anchor 聚合 pending/active 边的分数。"""
        scores: dict[str, float] = {}
        for e in self.store.edges_for_alias(surface, scope, (PENDING, ACTIVE)):
            anchor = e["anchor_user_id"]
            scores[anchor] = scores.get(anchor, 0.0) + float(e["confidence"])
        return scores

    def decide(self, surface: str, scope: str, group_id: str = "") -> Decision:
        """聚合判定：满足确认条件→active；多 anchor 接近→挂起；无候选→外部实体。"""
        scores = self.score_alias(surface, scope)
        if not scores:
            # 无候选：记外部实体（§7），不是"不是群友"，只是未解析
            seen = self.store.note_external(surface)
            if seen >= self.cfg.external_entity_min_seen:
                return Decision(surface, None, 0.0, [], "external",
                                f"未解析字符串出现 {seen} 次，建外部实体防误连")
            return Decision(surface, None, 0.0, [], "pending", "暂无候选边")

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top_anchor, top_score = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0

        # 冲突挂起（§4 [4]）
        if len(ranked) > 1 and top_score - second < self.w.near_threshold_gap:
            sources = sorted(self.store.sources_for_alias(surface, scope, top_anchor))
            return Decision(surface, None, top_score, sources, "conflict",
                            f"多候选分差 {top_score-second:.2f}<{self.w.near_threshold_gap}，挂起")

        sources = sorted(self.store.sources_for_alias(surface, scope, top_anchor))
        # manual 人工绑定 → active
        if "manual" in sources:
            confirmed = self._confirm(surface, scope, top_anchor)
            return Decision(surface, top_anchor, top_score, sources, "active",
                            "人工确认", confirmed)

        # 确认条件：分数达标且来源数达标
        need_sources = self.w.confirm_min_sources
        need_score = self.w.confirm_score

        if top_score >= need_score and len(sources) >= need_sources:
            confirmed = self._confirm(surface, scope, top_anchor)
            return Decision(surface, top_anchor, top_score, sources, "active",
                            f"分数 {top_score:.2f}≥{need_score:.2f} 且 {len(sources)} 源≥{need_sources}",
                            confirmed)

        # 单源高分 → pending 等结构共现
        note = f"分数 {top_score:.2f}、{len(sources)} 源，未达确认条件（需≥{need_score:.2f}且≥{need_sources}源）"
        return Decision(surface, top_anchor, top_score, sources, "pending", note)

    def _confirm(self, surface: str, scope: str, anchor: str) -> list[int]:
        """确认事件（§4 [5]）：写 active 边、相关 pending 边 superseded、union。"""
        alias_id = f"{scope}::{surface}"
        # 该 alias 下所有指向 anchor 的 pending → active（取最高分那条为准，其余 superseded）
        rows = self.store.edges_for_alias(surface, scope, (PENDING, ACTIVE))
        mine = [e for e in rows if e["anchor_user_id"] == anchor]
        if not mine:
            return []
        # 所有指向该 anchor 的证据边都转 active：保留完整审计链与聚合分数
        activated: list[int] = []
        for e in mine:
            self.store.activate_edge(e["id"])
            activated.append(int(e["id"]))
        # 其他 anchor 的 active 边若存在 → 撤销（一个别名只认一个锚点）
        for e in rows:
            if e["anchor_user_id"] != anchor and e["status"] == ACTIVE:
                self.store.set_edge_status(e["id"], REVOKED)
                self.store.log_revoke(e["anchor_user_id"], anchor, int(e["id"]))
        # union：确认同人（这里单 anchor 自身 union 到自己的根，多号同人由 !alias same 触发）
        self.store.union_find().find(anchor)
        return activated

    def confirm_same_person(self, user_a: str, user_b: str) -> None:
        """人工确认同人多号（!alias same），union 并查集；合并后外号集合互通，
        对同根成员已判定的外号补做一次拼音首字母加权。"""
        if self.store.union_find().union(user_a, user_b):
            self.store.log_union(user_a, user_b)
            for uid in self.store.union_find().component(user_a):
                for surface, sc in self.store.alias_scope_pairs(uid):
                    self._boost_pinyin(surface, uid, sc)

    # ---------------------------------------------------------------- 查询（§4 [6]）
    def resolve(self, surface: str, group_id: str) -> Decision:
        """查询顺序：本群 active → cluster 池 → 全局；返回歧义信息。"""
        scope = group_id
        active = self.store.has_active_alias(surface, scope)
        if active:
            # 检查名片冒用：同群其他人的 card 也叫这个名字
            anchors = {e["anchor_user_id"] for e in active}
            collisions = [
                e for e in self.store.edges_for_alias(surface, scope, (PENDING,))
                if e["source"] == "card_collision" and e["anchor_user_id"] not in anchors
            ]
            note = ""
            if collisions:
                others = sorted({e["anchor_user_id"] for e in collisions})
                note = f"（{', '.join(others)} 的群名片也为“{surface}”，但未确认指代其）"
            top = max(active, key=lambda e: e["confidence"])
            return Decision(surface, top["anchor_user_id"], float(top["confidence"]),
                            sorted(self.store.sources_for_alias(surface, scope, top["anchor_user_id"])),
                            "active", note, [int(top["id"])])

        # cluster 池：同 cluster 其他群的 active 作为高先验候选
        cluster = self.store.get_cluster(group_id)
        if cluster:
            prior_candidates: dict[str, float] = {}
            for other_gid in self.store.groups_in_cluster(cluster):
                if other_gid == group_id:
                    continue
                for e in self.store.has_active_alias(surface, other_gid):
                    prior_candidates[e["anchor_user_id"]] = max(
                        prior_candidates.get(e["anchor_user_id"], 0.0),
                        float(e["confidence"]) * self.w.cluster_factor,
                    )
            if prior_candidates:
                anchor = max(prior_candidates, key=prior_candidates.get)  # type: ignore[arg-type]
                return Decision(surface, anchor, prior_candidates[anchor], ["cluster_pool"],
                                "pending", "跨群 cluster 先验，需本群一次结构共现才升 active")

        # 全局：其他群 active（无 cluster，弱候选）
        all_active: dict[str, float] = {}
        rows = self._query_all_active(surface)
        for e in rows:
            all_active[e["anchor_user_id"]] = max(all_active.get(e["anchor_user_id"], 0.0),
                                                  float(e["confidence"]))
        if all_active:
            anchor = max(all_active, key=all_active.get)  # type: ignore[arg-type]
            return Decision(surface, anchor, all_active[anchor], ["global"],
                            "pending", "仅其他群有 active，本地无证据")

        return self.decide(surface, scope, group_id)

    def _query_all_active(self, surface: str) -> list[dict[str, Any]]:
        with self.store._lock:
            rows = self.store._conn.execute(
                """SELECT e.* FROM edges e JOIN aliases a ON a.alias_id=e.alias_id
                   WHERE a.surface=? AND e.status=?""", (surface, ACTIVE)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- 撤销（§10）
    def revoke_alias(self, surface: str, scope: str, anchor: str | None = None) -> int:
        rows = self.store.edges_for_alias(surface, scope, (ACTIVE, PENDING))
        n = 0
        for e in rows:
            if anchor and e["anchor_user_id"] != anchor:
                continue
            self.store.set_edge_status(e["id"], REVOKED)
            self.store.log_revoke(e["anchor_user_id"], anchor, int(e["id"]))
            n += 1
        self.store.rebuild_union_find()
        return n

    # ---------------------------------------------------------------- 管理展示
    def list_edges(self, surface: str, scope: str | None = None) -> list[dict[str, Any]]:
        if scope:
            return self.store.edges_for_alias(surface, scope)
        with self.store._lock:
            rows = self.store._conn.execute(
                """SELECT e.* FROM edges e JOIN aliases a ON a.alias_id=e.alias_id
                   WHERE a.surface=? ORDER BY e.confidence DESC, e.id DESC""", (surface,)
            ).fetchall()
        return [dict(r) for r in rows]

    def pending_queue(self, group_id: str | None = None) -> list[dict[str, Any]]:
        scope = group_id or ""
        with self.store._lock:
            if group_id:
                rows = self.store._conn.execute(
                    "SELECT * FROM edges WHERE status=? AND scope=? ORDER BY confidence DESC",
                    (PENDING, scope),
                ).fetchall()
            else:
                rows = self.store._conn.execute(
                    "SELECT * FROM edges WHERE status=? ORDER BY confidence DESC", (PENDING,)
                ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- OneBot 接入骨架（§11）
    def apply_judgments(self, judgments: list[Any], group_id: str,
                        valid_anchors: set[str]) -> set[str]:
        """把 LLM 的称呼判别写成 llm_inferred 票（§9：只加一票，不直接 active）。"""
        touched: set[str] = set()
        for j in judgments:
            alias = getattr(j, "alias", None)
            relation = getattr(j, "relation", "")
            anchor = getattr(j, "anchor", "")
            if relation != "yes" or not alias or anchor not in valid_anchors:
                continue
            eid = self.add_llm_vote(
                alias, anchor, group_id,
                confidence=1.0,  # llm_unit 0.40 * 1.0
                reason=getattr(j, "reason", ""),
            )
            if eid is not None:
                touched.add(alias)
        return touched

    def on_group_message(self, msg: dict[str, Any], judgments: list[Any] | None = None
                         ) -> list[Decision]:
        """处理一条群消息：规则强证据 + 可选 LLM 判别票 → 聚合判定。"""
        mi = msg.get("message_info") or {}
        ui = mi.get("user_info") or {}
        gi = mi.get("group_info") or {}
        group_id = str(gi.get("group_id") or "")
        user_id = str(ui.get("user_id") or "")
        if not group_id or not user_id:
            return []
        self.store.ensure_group(group_id, str(gi.get("group_name") or ""))

        extracted = extract_message(msg, self.cfg)
        # 名片变更
        old_card = self.store.get_card(group_id, user_id)
        new_card = str(ui.get("user_cardname") or "") or None
        if new_card and old_card != new_card:
            self.add_card_candidate(group_id, user_id, new_card, group_id)
        self.store.upsert_member(group_id, user_id, new_card, str(ui.get("user_nickname") or "") or None)

        touched: set[str] = set()
        # LLM 判别票（规则层只提供候选 anchor）
        if judgments:
            touched |= self.apply_judgments(
                judgments, group_id, {c.anchor for c in extracted.candidates}
            )
        return [self.decide(alias, group_id, group_id) for alias in touched]

    def needs_llm(self, msg: dict[str, Any]) -> tuple[bool, list[Any]]:
        """规则层抽到候选 anchor 时，才需要 LLM 判别称呼（§4 [3]）。"""
        extracted = extract_message(msg, self.cfg)
        return bool(extracted.candidates), extracted.candidates

    # ---------------------------------------------------------------- 历史回灌
    def ingest_history(
        self, messages: list[dict[str, Any]], group_id: str = "",
        decide_each: bool = True,
        judge: Any = None,
    ) -> dict[str, Any]:
        """历史回灌：规则强证据 + LLM 判别。judge 为可调用对象：
        judge(text, candidates, ctx_before, ctx_after) -> list[Judgment]
        """
        stats = {
            "total": len(messages), "processed": 0, "skipped": 0,
            "llm_calls": 0, "aliases_touched": set(), "decisions": [],
        }
        texts = [str(m.get("processed_plain_text") or "") for m in messages]
        for idx, m in enumerate(messages):
            if not isinstance(m, dict):
                stats["skipped"] += 1
                continue
            try:
                mi = m.get("message_info") or {}
                gi = mi.get("group_info") or {}
                gid = str(gi.get("group_id") or group_id or "")
                if not gid or bool(m.get("is_command")):
                    stats["skipped"] += 1
                    continue
                extracted = extract_message(m, self.cfg)
                judgments: list[Any] = []
                if judge and extracted.candidates and extracted.text:
                    try:
                        judgments = judge(
                            extracted.text, extracted.candidates,
                            [t for t in texts[max(0, idx - 2):idx] if t],
                            [t for t in texts[idx + 1:idx + 3] if t],
                        ) or []
                        if judgments:
                            stats["llm_calls"] += 1
                    except Exception:
                        judgments = []
                self.on_group_message(m, judgments=judgments)
                stats["processed"] += 1
                for j in judgments:
                    if getattr(j, "alias", None) and getattr(j, "relation", "") == "yes":
                        stats["aliases_touched"].add(j.alias)
            except Exception:
                stats["skipped"] += 1
        if decide_each:
            for alias in sorted(stats["aliases_touched"]):
                d = self.decide(alias, group_id or "global", group_id)
                if d.anchor or d.status == "external":
                    stats["decisions"].append(d)
        stats["aliases_touched"] = sorted(stats["aliases_touched"])
        return stats
