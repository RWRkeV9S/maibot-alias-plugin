"""核心引擎回归测试（LLM 判别范式）。本地运行：python test_engine.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from alias_core import Engine, Judgment, Settings, Store
from alias_core.extract import extract_message
from alias_core.pinyin import pinyin_initials

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK] {name} {detail}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


def new_eng():
    db = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
    return Engine(Store(db), Settings()), db


def msg(text: str, sender: str = "10001", at: str = "", group: str = "G1"):
    raw = []
    if at:
        raw.append({"type": "at", "data": {"target_user_id": at,
                    "target_user_cardname": "", "target_user_nickname": ""}})
    raw.append({"type": "text", "data": {"text": text}})
    return {
        "message_info": {
            "user_info": {"user_id": sender, "user_nickname": "发信人", "user_cardname": ""},
            "group_info": {"group_id": group, "group_name": "测试群"},
        },
        "raw_message": raw,
        "processed_plain_text": text,
    }


# 0. 拼音首字母
check("拼音首字母 张三", pinyin_initials("张三") == "zs", pinyin_initials("张三"))
check("拼音首字母 小明", pinyin_initials("小明") == "xm", pinyin_initials("小明"))
check("拼音首字母 纯字母", pinyin_initials("zs") == "zs", pinyin_initials("zs"))

# 1. 规则层只抽候选 anchor，不抓任何词当外号（显式声明正则已删）
eng, _ = new_eng()
ex = extract_message(msg("@10002 傻B 你又在摸鱼", at="10002"), eng.cfg)
check("规则层不抓骂人词", not hasattr(ex, "evidences"))
check("规则层给出候选 anchor", any(c.anchor == "10002" for c in ex.candidates))

ex = extract_message(msg("叫我小明"), eng.cfg)
check("强声明正则已删除", not hasattr(ex, "evidences"))
m = msg("叫我小明", sender="10001")
eng.on_group_message(m)
check("无 LLM 票不产边", not eng.store.edges_for_alias("小明", "G1"))

# 2. LLM 判 no 不产边
eng, _ = new_eng()
m = msg("@10002 傻B", at="10002")
eng.on_group_message(m, judgments=[Judgment("10002", "傻B", "no", "骂人")])
check("LLM 判 no 不产边", not eng.store.edges_for_alias("傻B", "G1"))

# 3. LLM 判 yes 产 pending 边，不直接 active（单票 0.40 < 0.70）
eng, _ = new_eng()
m = msg("@10002 小明 你来了", at="10002")
eng.on_group_message(m, judgments=[Judgment("10002", "小明", "yes", "外号称呼")])
d0 = eng.decide("小明", "G1", "G1")
check("单票 LLM 只到 pending", d0.status == "pending", f"status={d0.status} score={d0.score:.2f}")
check("单票分数=0.40", abs(d0.score - 0.40) < 1e-6, f"score={d0.score:.2f}")

# 4. 两次独立 LLM 判别达标 → active（0.80 >= 0.70 且 2 票 >= 2 源）
eng, _ = new_eng()
eng.on_group_message(msg("@10002 小明 来了", at="10002"),
                     judgments=[Judgment("10002", "小明", "yes", "称呼")])
eng.on_group_message(msg("小明 你在吗 @10002", at="10002"),
                     judgments=[Judgment("10002", "小明", "yes", "称呼")])
d2 = eng.decide("小明", "G1", "G1")
check("两票 LLM 达 active", d2.status == "active", f"status={d2.status} score={d2.score:.2f} src={d2.sources}")

# 5. LLM 不能认领规则层未给出的 anchor（防越权）
eng, _ = new_eng()
m = msg("@10002 你好", at="10002")
eng.on_group_message(m, judgments=[Judgment("99999", "小明", "yes", "乱认")])
check("LLM 越权 anchor 被拒", not eng.store.edges_for_alias("小明", "G1"))

# 6. 保护名单/泛用称谓拦截已删除：老板/老王等照常通过 parse
from alias_core import parse_judgments
cfg = Settings()
js = parse_judgments('{"judgments":[{"anchor":"10002","alias":"老板","relation":"yes"},'
                     '{"anchor":"10002","alias":"老王","relation":"yes"}]}',
                     {"10002"}, cfg)
check("泛用称谓不再被拦截", len(js) == 2, f"n={len(js)}")
eng, _ = new_eng()
eng.on_group_message(msg("@10002 老板 在吗", at="10002"),
                     judgments=[Judgment("10002", "老板", "yes", "称呼")])
check("泛用称谓可产边", len(eng.store.edges_for_alias("老板", "G1")) == 1)

# 7. 撤销重建
eng, _ = new_eng()
eng.on_group_message(msg("@10002 小明", at="10002"),
                     judgments=[Judgment("10002", "小明", "yes")])
eng.on_group_message(msg("@10002 小明 在吗", at="10002"),
                     judgments=[Judgment("10002", "小明", "yes")])
eng.decide("小明", "G1", "G1")
n = eng.revoke_alias("小明", "G1")
check("撤销清空 active", n >= 1 and not eng.store.has_active_alias("小明", "G1"), f"revoked={n}")

# 8. 拼音首字母加权（正向）：先判 张三，再判 zs → zs 获得 0.50 加权
eng, _ = new_eng()
eng.on_group_message(msg("@10002 张三 来了", at="10002"),
                     judgments=[Judgment("10002", "张三", "yes", "称呼")])
check("张三已入外号集合", "张三" in eng.store.alias_set_for_user("10002", "G1"))
eng.on_group_message(msg("@10002 zs 在吗", at="10002"),
                     judgments=[Judgment("10002", "zs", "yes", "缩写称呼")])
ds = eng.decide("zs", "G1", "G1")
check("zs 获得拼音加权并达 active",
      ds.status == "active" and abs(ds.score - 0.90) < 1e-6 and "pinyin_init" in ds.sources,
      f"status={ds.status} score={ds.score:.2f} src={ds.sources}")

# 9. 拼音首字母加权（反向）：zs 先到（pending），后判 张三 → 回头给 zs 补加权
eng, _ = new_eng()
eng.on_group_message(msg("@10002 zs 在吗", at="10002"),
                     judgments=[Judgment("10002", "zs", "yes", "缩写称呼")])
eng.on_group_message(msg("@10002 张三 来了", at="10002"),
                     judgments=[Judgment("10002", "张三", "yes", "称呼")])
ds2 = eng.decide("zs", "G1", "G1")
check("反向拼音加权生效", ds2.status == "active" and "pinyin_init" in ds2.sources,
      f"status={ds2.status} score={ds2.score:.2f} src={ds2.sources}")

# 10. 并查集同人多号：外号集合互通，zs 挂到同根另一 QQ 也能加权
eng, _ = new_eng()
eng.on_group_message(msg("@10002 张三 来了", at="10002"),
                     judgments=[Judgment("10002", "张三", "yes", "称呼")])
eng.confirm_same_person("10002", "10003")
check("并查集外号集合互通",
      "张三" in eng.store.alias_set_for_user("10003", "G1"))
eng.on_group_message(msg("@10003 zs 在吗", at="10003"),
                     judgments=[Judgment("10003", "zs", "yes", "缩写称呼")])
ds3 = eng.decide("zs", "G1", "G1")
check("并查集共享外号触发拼音加权", ds3.status == "active" and "pinyin_init" in ds3.sources,
      f"status={ds3.status} score={ds3.score:.2f} src={ds3.sources}")

print(f"\n汇总：通过 {PASS}，失败 {FAIL}")
sys.exit(1 if FAIL else 0)
