"""别名映射系统的默认配置与可调权重。

设计目标：宁可 pending 也别误连（误连代价远大于漏连）。
规则层只抽候选 anchor（被 @ / 被回复），称呼判别全部交给 LLM；
不再有显式声明正则，也没有保护名单/泛用称谓拦截。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Weights:
    # 结构信号（§3）
    at_cooccur: float = 0.45          # 旧规则保留兼容，不再自动产生
    reply_chain: float = 0.40         # 旧规则保留兼容，不再自动产生
    card_history: float = 0.15        # 群名片自称，低权重
    pinyin_init: float = 0.50         # 拼音首字母加权：已判定外号的缩写（如 张三→zs）
    cluster_pool: float = 0.35        # 跨群 cluster 池先验（再乘 cluster_factor）
    # LLM 是中文称呼识别的主要手段（规则层无法可靠切词），单票权重
    # 0.40，使 2 次独立判别即可达确认阈值。
    llm_unit: float = 0.40            # 模型一票 = llm_unit * confidence

    # 确认条件（§3）
    confirm_score: float = 0.70
    confirm_min_sources: int = 2
    near_threshold_gap: float = 0.20  # 多 anchor 分差小于此值 → 挂起

    # cluster 迁移（§8）
    cluster_factor: float = 1.0
    cluster_migrate_high: float = 0.60  # prior>=此值 一次结构共现即 active
    cluster_migrate_low: float = 0.30   # 低于此值不迁移
    cluster_overlap_threshold: float = 0.70


@dataclass
class Settings:
    weights: Weights = field(default_factory=Weights)

    # 外部实体：未解析字符串出现次数达到此值建 external_entities（§7）
    external_entity_min_seen: int = 10

    # 别名表面形式合法长度
    alias_min_len: int = 1
    alias_max_len: int = 16
