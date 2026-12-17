# maibot-alias-plugin

MaiBot 群聊别名映射插件：从群聊历史里学习「外号 / 简称 / 拼音缩写 → 真实 QQ 号」映射。

**核心原则**

- 别名进边表，QQ 号进并查集；证据累积投票定案，**LLM 只投票不定案**
- 规则层只抽候选 anchor（被 @ / 被回复的人）+ 文本，称呼识别交给 LLM
- 已判定外号与它的拼音首字母缩写互相加权（如 `张三 → zs`）
- 群名片是自称、外号是他称；名片撞已确认他称会拦截并记录
- 全链路可撤销、带证据、可审计

## 判别流程

1. **规则抽取**（`alias_core/extract.py`）
   - 只取 `raw_message` 里 `type=text` 的段，剥掉 `[占位符]` 与 URL
   - 抽候选 anchor：被 @ 的人、被回复的人（排除发送者自己）
   - 不再有显式声明正则，也没有保护名单/泛用称谓拦截
2. **LLM 判别**（`alias_core/llm_judge.py`）
   - 仅当抽到候选 anchor 时调用 LLM（批量 prompt，按 `msg_index` 返回）
   - 模型输出 `{"anchor":"QQ","alias":"称呼词","relation":"yes|no","reason":"..."}`
   - 只接受规则层给出的合法 anchor；`relation=yes` 记一票 `llm_unit=0.40`
3. **证据累积与判定**（`alias_core/engine.py`）
   - 同一 `(外号, anchor)` 的边分值相加；来源数达标才确认
   - 多候选分差 `< 0.20` → `conflict` 挂起；无候选字符串出现 ≥10 次 → 记外部实体
4. **拼音首字母加权**（`alias_core/pinyin.py`）
   - 并查集维护每个用户（含同人多号）的外号集合
   - 已判定外号与其缩写互相补一条 `pinyin_init` 边（0.50）

## 权重与确认条件（`alias_core/config.py`）

| 来源 | 分值 |
| --- | --- |
| `manual`（`!alias set` 人工绑定） | 直接 active |
| `llm_inferred` | `0.40 × confidence`，按边累加 |
| `pinyin_init` | 0.50 |
| `card_history` | 0.15 |
| `cluster_pool` | 0.35（仅跨群查询先验） |

确认条件：`score ≥ 0.70` 且 `来源数 ≥ 2`（非 LLM 来源按名去重，`llm_inferred` 按边计数）。
典型组合：LLM 两票 = 0.80 / 2 源 → active；LLM 一票 + 名片 = 0.55 → pending；
`张三` 已确认后 `zs` 得 0.50 + LLM 一票 0.40 = 0.90 / 2 源 → active。

## 安装

把本目录放到 MaiBot 的 `plugins/` 下（目录名任意，例如 `alias_plugin`），重启服务或等待热重载。
插件 ID 为 `local.eddy.alias`，数据目录 `data/plugins/local.eddy.alias/alias.db`。

依赖：`msgpack`、`jieba`（离线工具需要），`pypinyin` 可选（缺失时用 GBK 边界表兜底）。

## 配置

在插件配置的 `admin.user_ids` 里填管理员 QQ 号，否则所有 `!alias` 管理命令都会返回
`你好像没有这个权限欸`。权重可在 `weights` 节覆盖。

## 命令（仅管理员）

| 命令 | 说明 |
| --- | --- |
| `!alias backfill [条数]` | 读本群最近历史消息，批量 LLM 判别后累积判定 |
| `!alias show <外号>` | 查询外号指向（含名片冒用附注） |
| `!alias set <外号> <@QQ>` | 人工绑定（manual，直接 active） |
| `!alias del <外号> [QQ]` | 撤销绑定，重建并查集 |
| `!alias list <外号>` | 列出所有候选边及证据 |
| `!alias pending` | 查看待审阅队列 |
| `!alias same <@A> <@B>` | 人工确认两个 QQ 号是同一人（union，外号集合互通） |
| `!cluster bind <群A> <群B>` | 手动划入同一 cluster |

## 目录结构

```
alias_plugin/
├── _manifest.json
├── plugin.py                 # 插件外壳：ON_MESSAGE 旁路 + 命令 + LLM 判别接线
├── test_engine.py            # 核心引擎回归测试（20 项）
├── alias_core/
│   ├── config.py             # 默认权重（可调）
│   ├── store.py              # SQLite schema / 边表 / 并查集 / 撤销重建
│   ├── extract.py            # 规则层：只抽候选 anchor，不凭空抓词
│   ├── pinyin.py             # 拼音首字母（pypinyin / GBK 边界兜底）
│   ├── llm_judge.py          # LLM 判别：单条/批量 prompt + JSON 解析
│   └── engine.py             # 证据累积 / 聚合判定 / 确认 / 名片冲突 / 回灌
└── tools/
    ├── backfill_from_db.py   # 离线回灌（批量 LLM 判别，--clear 清空重建）
    ├── mine_clean.py         # 干净候选池挖掘（词性加权 + 呼语加分）
    ├── judge_candidates.py   # 候选词抽例句送 LLM 判别
    ├── show_matches.py       # 查看 active/pending（QQ 反查用户名）
    └── report.py             # 从 alias.db 直接出报告
```

## 离线工具

历史回灌（读 `data/MaiBot.db` 的 `mai_messages`，批量送 LLM 判别，清空重建）：

```bash
cd /root/MaiBot
.venv/bin/python plugins/alias_plugin/tools/backfill_from_db.py \
  --db data/MaiBot.db --data-dir data/plugins/local.eddy.alias \
  --limit 2500 --group <群号> --clear
```

查看当前匹配结果：

```bash
.venv/bin/python plugins/alias_plugin/tools/show_matches.py \
  --data-dir data/plugins/local.eddy.alias --top 30
```

干净候选池挖掘（环境变量 `MAIBOT_DB` / `ALIAS_GROUP` / `ALIAS_LIMIT`）：

```bash
MAIBOT_DB=data/MaiBot.db ALIAS_GROUP=<群号> ALIAS_LIMIT=2500 \
  .venv/bin/python plugins/alias_plugin/tools/mine_clean.py
```

## 测试

```bash
cd alias_plugin
python test_engine.py
```

覆盖：规则层只抽 anchor、单票 pending / 两票 active、越权 anchor 拒绝、撤销重建、
拼音首字母正向/反向加权、并查集同人外号互通等 20 项。

## License

MIT
