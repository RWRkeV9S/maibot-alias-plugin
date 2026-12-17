"""群聊别名映射插件（MaiBot SDK 2.8.1 / 宿主 1.2.5+）。

把 alias_core 引擎接到 OneBot 群消息与 !alias 管理命令。
MVP：规则抽取 + 证据累积 + 聚合判定 + 名片冲突拦截 + 撤销审计；
LLM 投票与 cluster 迁移已实现在核心层，命令入口逐步开放。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, List

from maibot_sdk import Command, EventHandler, Field, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import EventType

# 插件由 Runner 以文件路径方式加载，自身目录不一定在 sys.path；
# 显式注入后再导入 alias_core，保证无论包上下文如何都能找到。
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from alias_core import Engine, Evidence, Settings, Store  # noqa: E402
from alias_core.config import Weights  # noqa: E402
from alias_core.extract import extract_message  # noqa: E402
from alias_core.llm_judge import (  # noqa: E402
    SYSTEM_PROMPT, Judgment, build_batch_prompt, parse_batch_judgments,
)

NO_PERMISSION_TEXT = "你好像没有这个权限欸"


# ---------------------------------------------------------------- 配置
class AliasPluginSection(PluginConfigBase):
    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0
    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(default="1.0.0", description="配置版本")


class AliasAdminConfig(PluginConfigBase):
    __ui_label__ = "管理员"
    __ui_icon__ = "shield"
    __ui_order__ = 1
    user_ids: List[str] = Field(
        default_factory=list,
        description="允许执行 !alias 管理命令的管理员 QQ 号；留空则全部拒绝",
    )


class AliasEngineConfig(PluginConfigBase):
    __ui_label__ = "引擎"
    __ui_icon__ = "settings"
    __ui_order__ = 2
    min_external_seen: int = Field(
        default=10, description="未解析字符串出现多少次后记为外部实体（防误连）"
    )
    debug_log: bool = Field(default=False, description="是否打印抽取/判定调试日志")
    history_limit: int = Field(
        default=500, description="!alias backfill 默认回灌的历史消息条数"
    )
    history_hours: float = Field(
        default=720.0, description="!alias backfill 默认回溯小时数（默认 720=30 天）"
    )


class AliasWeightsConfig(PluginConfigBase):
    __ui_label__ = "权重"
    __ui_icon__ = "sliders"
    __ui_order__ = 3
    at_cooccur: float = Field(default=0.45, description="@共现权重")
    reply_chain: float = Field(default=0.40, description="回复链权重")
    card_history: float = Field(default=0.15, description="群名片自称权重")
    pinyin_init: float = Field(default=0.50, description="拼音首字母加权权重（已判定外号→缩写）")
    cluster_pool: float = Field(default=0.35, description="跨群cluster先验权重")
    llm_unit: float = Field(default=0.40, description="LLM 单票基数（两次判别达确认阈值）")
    confirm_score: float = Field(default=0.70, description="确认分数阈值")
    confirm_min_sources: int = Field(default=2, description="确认最少证据源数")
    near_threshold_gap: float = Field(default=0.20, description="多候选挂起分差")


class AliasConfig(PluginConfigBase):
    plugin: AliasPluginSection = Field(default_factory=AliasPluginSection)
    admin: AliasAdminConfig = Field(default_factory=AliasAdminConfig)
    engine: AliasEngineConfig = Field(default_factory=AliasEngineConfig)
    weights: AliasWeightsConfig = Field(default_factory=AliasWeightsConfig)


class AliasPlugin(MaiBotPlugin):
    config_model = AliasConfig

    # ------------------------------------------------------------ 生命周期
    async def on_load(self) -> None:
        self._engine: Engine | None = None
        try:
            self._init_engine()
            self.ctx.logger.info("群聊别名映射插件已加载，数据目录: %s", self.ctx.paths.data_dir)
        except Exception as exc:
            self.ctx.logger.error("别名引擎初始化失败: %s", exc)

    def _init_engine(self) -> None:
        cfg = self._build_settings()
        store = Store(self.ctx.paths.data_dir / "alias.db")
        self._engine = Engine(store, cfg)

    def _build_settings(self) -> Settings:
        s = Settings()
        try:
            w = self.config.weights
            s.weights = Weights(
                at_cooccur=float(w.at_cooccur),
                reply_chain=float(w.reply_chain),
                card_history=float(w.card_history),
                pinyin_init=float(w.pinyin_init),
                cluster_pool=float(w.cluster_pool),
                llm_unit=float(w.llm_unit),
                confirm_score=float(w.confirm_score),
                confirm_min_sources=int(w.confirm_min_sources),
                near_threshold_gap=float(w.near_threshold_gap),
            )
        except Exception:
            pass
        try:
            s.external_entity_min_seen = int(self.config.engine.min_external_seen)
        except Exception:
            pass
        return s

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        if scope == "self":
            try:
                if self._engine is not None:
                    self._engine.store.close()
                self._init_engine()
                self.ctx.logger.info("别名插件配置已更新，引擎重建完成 version=%s", version)
            except Exception as exc:
                self.ctx.logger.error("别名引擎重建失败: %s", exc)

    async def on_unload(self) -> None:
        if getattr(self, "_engine", None) is not None:
            try:
                self._engine.store.close()
            except Exception:
                pass

    # ------------------------------------------------------------ 工具方法
    def _eng(self) -> Engine | None:
        return getattr(self, "_engine", None)

    async def _is_admin(self, user_id: str) -> bool:
        try:
            ids = {str(x) for x in (self.config.admin.user_ids or [])}
        except Exception:
            ids = set()
        return bool(ids) and user_id in ids

    def _get_user_id(self, kwargs: dict[str, Any], message: dict[str, Any] | None = None) -> str:
        for src in (kwargs, message or {}):
            uid = src.get("user_id") or src.get("sender_id")
            if uid:
                return str(uid)
        mi = (message or {}).get("message_info") or {}
        ui = mi.get("user_info") or {}
        return str(ui.get("user_id") or "")

    @staticmethod
    def _deep_get(data: dict[str, Any], *keys: str) -> Any:
        cur: Any = data
        for k in keys:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(k)
        return cur

    def _first_text(self, *values: Any) -> str:
        for v in values:
            if v is not None and str(v).strip():
                return str(v).strip()
        return ""

    @staticmethod
    def _strip_at(s: str) -> str:
        m = re.search(r"@?(\d{5,12})", s)
        return m.group(1) if m else ""

    def _group_of(self, kwargs: dict[str, Any], message: dict[str, Any] | None) -> str:
        mi = (message or {}).get("message_info") or {}
        gi = mi.get("group_info") or {}
        return self._first_text(
            kwargs.get("group_id"), gi.get("group_id"),
            self._deep_get(message or {}, "group_info", "group_id"),
        )

    async def _reply(self, stream_id: str, text: str):
        await self.ctx.send.text(text, stream_id)
        return True, text, 1

    async def _admin_or_deny(self, stream_id: str, user_id: str) -> bool:
        if await self._is_admin(user_id):
            return True
        await self.ctx.send.text(NO_PERMISSION_TEXT, stream_id)
        return False

    # ------------------------------------------------------------ LLM 判别
    async def _llm_judge_items(
        self, items: list[dict], cfg: Settings, stream_id: str = ""
    ) -> dict[int, list[Judgment]]:
        """把待判别消息分批送 LLM（utils 任务），返回 {gidx: [Judgment]}。"""
        out: dict[int, list[Judgment]] = {}
        batch = 12
        total = (len(items) + batch - 1) // batch
        for b in range(total):
            chunk = items[b * batch:(b + 1) * batch]
            prompt = SYSTEM_PROMPT + "\n\n" + build_batch_prompt(chunk)
            valid = {
                i: {str(c["anchor"]) for c in it["candidates"]}
                for i, it in enumerate(chunk)
            }
            raw = ""
            try:
                resp = await self.ctx.llm.generate(
                    prompt=prompt, task_name="utils", temperature=0.0,
                )
                if isinstance(resp, dict):
                    raw = str(resp.get("response") or "")
            except Exception as exc:
                self.ctx.logger.warning("[alias] LLM 判别批次 %s 失败: %s", b + 1, exc)
            for j in parse_batch_judgments(raw, valid, cfg):
                if j.relation == "yes" and j.alias:
                    gidx = chunk[j.msg_index]["gidx"]
                    out.setdefault(gidx, []).append(j)
            if stream_id and (b + 1) % 5 == 0:
                await self.ctx.send.text(f"LLM 判别中… {b + 1}/{total} 批", stream_id)
        return out

    # ------------------------------------------------------------ 群消息旁路监听
    @EventHandler(
        "alias_message_observer",
        description="旁路监听群消息，抽取外号/@共现/reply/名片证据并累积判定",
        event_type=EventType.ON_MESSAGE,
        intercept_message=False,
        weight=-20,
    )
    async def observe_message(self, message: dict[str, Any] | None = None, **kwargs: Any) -> None:
        eng = self._eng()
        if eng is None:
            return
        try:
            if not bool(self.config.plugin.enabled):
                return
        except Exception:
            return
        msg = message if isinstance(message, dict) else kwargs.get("message", {})
        if not isinstance(msg, dict):
            return
        group_id = self._first_text(
            kwargs.get("group_id"),
            self._deep_get(msg, "message_info", "group_info", "group_id"),
            msg.get("group_id"),
        )
        if not group_id or bool(msg.get("is_command")):
            return
        try:
            decisions = eng.on_group_message(msg)
            if bool(self.config.engine.debug_log):
                for d in decisions:
                    self.ctx.logger.info(
                        "[alias] group=%s alias=%s -> anchor=%s status=%s score=%.2f src=%s",
                        group_id, d.alias, d.anchor, d.status, d.score, d.sources,
                    )
        except Exception as exc:
            self.ctx.logger.warning("[alias] 消息处理异常: %s", exc)

    # ------------------------------------------------------------ 管理命令
    @Command(
        "alias_set",
        description="!alias set <外号> <@QQ> 手动绑定外号到 QQ 号（管理员）",
        pattern=r"^!alias\s+set\s+(?P<arg>.+)$",
    )
    async def handle_alias_set(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        arg = str(kwargs.get("arg") or "").strip()
        parts = arg.rsplit(None, 1)
        if len(parts) < 2:
            return await self._reply(stream_id, "用法：!alias set <外号> <@QQ号>")
        alias, target = parts[0].strip(), self._strip_at(parts[1])
        if not alias or not target:
            return await self._reply(stream_id, "用法：!alias set <外号> <@QQ号>")
        group_id = self._group_of(kwargs, message) or "global"
        eng.add_evidence(Evidence(alias=alias, anchor=target, source="manual",
                                  confidence=1.0, detail={"manual": True}), group_id)
        d = eng.decide(alias, group_id, group_id)
        return await self._reply(stream_id, f"已绑定：{alias} → {target}（状态：{d.status}）")

    @Command(
        "alias_del",
        description="!alias del <外号> [QQ号] 撤销别名绑定（管理员）",
        pattern=r"^!alias\s+del\s+(?P<arg>.+)$",
    )
    async def handle_alias_del(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        parts = str(kwargs.get("arg") or "").strip().split()
        if not parts:
            return await self._reply(stream_id, "用法：!alias del <外号> [QQ号]")
        alias = parts[0]
        target = self._strip_at(parts[1]) if len(parts) > 1 else None
        group_id = self._group_of(kwargs, message) or "global"
        n = eng.revoke_alias(alias, group_id, target)
        return await self._reply(stream_id, f"已撤销 {alias} 的 {n} 条边，并查集已从日志重建。")

    @Command(
        "alias_list",
        description="!alias list <外号> 列出该外号的所有候选边及证据",
        pattern=r"^!alias\s+list\s+(?P<arg>.+)$",
    )
    async def handle_alias_list(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        alias = str(kwargs.get("arg") or "").strip()
        edges = eng.list_edges(alias, self._group_of(kwargs, message) or None)
        if not edges:
            return await self._reply(stream_id, f"没有关于「{alias}」的边。")
        lines = [f"「{alias}」共 {len(edges)} 条边："]
        for e in edges[:20]:
            lines.append(f"  #{e['id']} {e['anchor_user_id']} [{e['status']}] {e['source']} {float(e['confidence']):.2f}")
        return await self._reply(stream_id, "\n".join(lines))

    @Command(
        "alias_show",
        description="!alias show <外号> 查询外号指向（含名片碰撞附注）",
        pattern=r"^!alias\s+show\s+(?P<arg>.+)$",
    )
    async def handle_alias_show(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        alias = str(kwargs.get("arg") or "").strip()
        d = eng.resolve(alias, self._group_of(kwargs, message) or "global")
        if d.anchor:
            text = f"「{alias}」→ {d.anchor}（{d.status}，分数 {d.score:.2f}，来源 {d.sources}）{d.note}"
        else:
            text = f"「{alias}」暂未解析（{d.status}）。{d.note}"
        return await self._reply(stream_id, text)

    @Command(
        "alias_backfill",
        description="!alias backfill [条数] 读取本群历史聊天记录，累积证据并判断别名映射（管理员）",
        pattern=r"^!alias\s+backfill(?:\s+(?P<arg>\d+))?$",
    )
    async def handle_alias_backfill(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        group_id = self._group_of(kwargs, message)
        if not group_id:
            return await self._reply(stream_id, "只能在群里回灌历史记录（未识别到群号）。")

        raw_arg = str(kwargs.get("arg") or "").strip()
        try:
            limit = int(raw_arg) if raw_arg else int(self.config.engine.history_limit)
        except Exception:
            limit = 500
        limit = max(1, min(limit, 5000))
        hours = float(self.config.engine.history_hours)

        await self.ctx.send.text(f"正在读取本群最近历史消息（最多 {limit} 条／{int(hours)} 小时）并判断别名…", stream_id)
        try:
            resp = await self.ctx.message.get_recent(
                chat_id=group_id, limit=limit, hours=hours,
            )
        except Exception as exc:
            return await self._reply(stream_id, f"读取历史记录失败：{exc}")

        if not isinstance(resp, dict) or not resp.get("success"):
            err = resp.get("error") if isinstance(resp, dict) else "未知错误"
            return await self._reply(stream_id, f"读取历史记录失败：{err}")
        messages = resp.get("messages") or []
        if not messages:
            return await self._reply(stream_id, "历史记录为空，无可回灌消息。")

        # 规则层只给候选 anchor + 文本/上下文，称呼交给 LLM 判别（§9）
        texts = [str(m.get("processed_plain_text") or "") for m in messages if isinstance(m, dict)]
        judge_items: list[dict] = []
        for idx, m in enumerate(messages):
            if not isinstance(m, dict) or bool(m.get("is_command")):
                continue
            ex = extract_message(m, eng.cfg)
            if ex.candidates and ex.text:
                judge_items.append({
                    "gidx": idx,
                    "text": ex.text,
                    "candidates": [{"anchor": c.anchor, "card": c.card, "nickname": c.nickname}
                                   for c in ex.candidates],
                    "before": [t for t in texts[max(0, idx - 2):idx] if t],
                    "after": [t for t in texts[idx + 1:idx + 3] if t],
                })
        await self.ctx.send.text(f"需 LLM 判别 {len(judge_items)} 条，开始批量判别…", stream_id)
        by_gidx = await self._llm_judge_items(judge_items, eng.cfg, stream_id)

        cursor = {"i": 0}

        def judge(text, candidates, ctx_before, ctx_after):
            ci = cursor["i"]
            if ci < len(judge_items):
                cursor["i"] += 1
                return by_gidx.get(judge_items[ci]["gidx"], [])
            return []

        stats = eng.ingest_history(messages, group_id=group_id, judge=judge)
        decisions = stats["decisions"]
        active = [d for d in decisions if d.status == "active"]
        pending = [d for d in decisions if d.status == "pending"]
        lines = [
            f"历史回灌完成：读取 {stats['total']} 条，处理 {stats['processed']} 条，"
            f"跳过 {stats['skipped']} 条，涉及 {len(stats['aliases_touched'])} 个外号。",
            f"已确认 {len(active)} 个，待审阅 {len(pending)} 个。",
        ]
        if active:
            lines.append("【已确认】")
            for d in active[:15]:
                lines.append(f"  {d.alias} → {d.anchor}（{d.score:.2f}／{d.sources}）")
        if pending:
            lines.append("【待审阅】")
            for d in pending[:10]:
                lines.append(f"  {d.alias} → {d.anchor}（{d.score:.2f}／{d.sources}）")
        text = "\n".join(lines)
        await self.ctx.send.text(text, stream_id)
        return True, text, 1

    @Command(
        "alias_pending",
        description="!alias pending 查看待审阅候选队列",
        pattern=r"^!alias\s+pending$",
    )
    async def handle_alias_pending(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        q = eng.pending_queue(self._group_of(kwargs, message) or None)
        if not q:
            return await self._reply(stream_id, "待审阅队列为空。")
        lines = [f"待审阅 {len(q)} 条："]
        for e in q[:20]:
            lines.append(f"  #{e['id']} {e['scope']} {e['alias_id']} → {e['anchor_user_id']} [{e['source']}] {float(e['confidence']):.2f}")
        return await self._reply(stream_id, "\n".join(lines))

    @Command(
        "alias_same",
        description="!alias same <@A> <@B> 人工确认两个 QQ 号为同一人",
        pattern=r"^!alias\s+same\s+(?P<arg>.+)$",
    )
    async def handle_alias_same(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        ids = re.findall(r"\d{5,12}", str(kwargs.get("arg") or ""))
        if len(ids) < 2:
            return await self._reply(stream_id, "用法：!alias same <@A> <@B>")
        eng.confirm_same_person(ids[0], ids[1])
        same = eng.store.union_find().same(ids[0], ids[1])
        return await self._reply(stream_id, f"{ids[0]} 与 {ids[1]} 已确认为同一人（同根={same}）。")

    @Command(
        "cluster_bind",
        description="!cluster bind <群A> <群B> 手动把两个群划入同一 cluster",
        pattern=r"^!cluster\s+bind\s+(?P<arg>.+)$",
    )
    async def handle_cluster_bind(self, stream_id: str = "", **kwargs: Any):
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        if not await self._admin_or_deny(stream_id, self._get_user_id(kwargs, message)):
            return False, NO_PERMISSION_TEXT, 1
        eng = self._eng()
        if eng is None:
            return await self._reply(stream_id, "别名引擎未初始化。")
        gids = re.findall(r"\d{5,15}", str(kwargs.get("arg") or ""))
        if len(gids) < 2:
            return await self._reply(stream_id, "用法：!cluster bind <群A号> <群B号>")
        cluster_id = f"cluster:{min(gids)}:{max(gids)}"
        for gid in gids:
            eng.store.ensure_group(gid)
            eng.store.set_cluster(gid, cluster_id)
        return await self._reply(stream_id, f"已将 {', '.join(gids)} 绑定到 {cluster_id}。")


def create_plugin() -> AliasPlugin:
    return AliasPlugin()
