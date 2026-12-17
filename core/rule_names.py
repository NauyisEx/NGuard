"""规则名与「直接处置通道」的具名常量 —— **跨模块契约的唯一来源**。

为什么单独一个文件
------------------
「命中某个词表就**直接处置**（不等群处置动作、不等处置阈值）」这件事，
天然横跨三处：

* **规则**（``core/rules/wordlist.py``）产出结论，并且**必须**用这里的名字；
* **决策**（``core/decision.py``）要按**规则名**判断"这条是直接通道"，
  从而注入动作；
* **策略桥接**（``core/stages_builtin.py``）按字段开关决定是否允许注入。

如果规则名以**字面量**散落在三处，那么"谁算直接通道"就有三份定义 ——
改一个名字会让注入**静默失效**（配置开着、动作不执行，且不报错）。
这正是本项目反复吃亏的那一类缺陷，所以这里把它收成一个常量 + 一张映射表，
并由契约测试钉住（见 ``tests/test_direct_channel_contract.py``）。

⚠️ 本模块只放**常量**，不放逻辑：它被规则层与决策层同时 import，
一旦引入逻辑就会形成环。
"""

from __future__ import annotations

from .models import ActionKind

# ---------------------------------------------------------------------------
# 规则名
# ---------------------------------------------------------------------------

#: 规则名
# ---------------------------------------------------------------------------

#: ★ v0.64.0 新词表系统的**唯一**词表规则名。
#:
#: 新模型下"词表"是**实体**（每份表自带生效群/后果/是否强制），不再有
#: `blacklist` / `sensitive` / `danger` 这些固定种类 ⇒ 也**没有三条按 kind 的规则**了，
#: 只有这一条通用规则；"是哪份表命中"由 `materials["wl_hits"]`（见规格 §13.1）表达。
#: 于是 `DIRECT_CHANNEL_RULES` 那种"按固定 kind 派生"的写法随之作废（§13.2）。
RULE_WORDLIST = "wordlist"

#: ★ **模型规则**的名字（会真的调用大模型 ⇒ 可被"命中即短路"跳过）。
#:
#: 为什么要是常量：`core/stages_builtin.MODEL_RULE_NAMES` 靠它**白名单**判定
#: "哪些规则可以被跳过"。改规则名而不同步这里，短路会**静默失效**
#: （表现为"说好的省钱没有发生"），或者更糟 —— 判错成模型规则而把本地规则跳掉。
RULE_LLM = "llm"

#: 黑名单词表规则（命中 → VIOLATION）。**v0.64.0 起由 :data:`RULE_WORDLIST` 取代**，
#: 这两个常量与下面的通道映射保留到决策层改完为止（删早了会让插件起不来）。
#: 改动它会同时影响直接通道判定，必须同步 :data:`DIRECT_CHANNEL_ACTIONS` 与契约测试。
RULE_WORDLIST_BLACKLIST = "wordlist_blacklist"

#: 危险词表规则（命中 → VIOLATION，且默认直接处置）。
RULE_WORDLIST_DANGER = "wordlist_danger"

# ---------------------------------------------------------------------------
# 直接处置通道
# ---------------------------------------------------------------------------

#: **哪些规则的命中值得"直接处置"**（不受处置阈值影响、动作在群动作之上追加）。
#:
#: 「直接」的边界（三条，与安全契约 SC-1…SC-7 配套）：
#: * 只**追加**动作，**不做减法** —— 群已配的警告/通知照旧执行；
#: * **不覆盖** ``enforcement_mode``（「只上报」群一律不注入，见
#:   :func:`core.stages_builtin.decision_config_from_policy` 的收窄）；
#: * **不改**记录里的严重度（记录必须保持真实）。
DIRECT_CHANNEL_RULES: frozenset[str] = frozenset(
    {RULE_WORDLIST_BLACKLIST, RULE_WORDLIST_DANGER}
)

#: 每个直接通道命中时**要注入的动作**（顺序即执行顺序，见
#: :data:`core.decision.ACTION_ORDER`）。撤回永远在最前 —— 先让内容消失。
DIRECT_CHANNEL_ACTIONS: dict[str, tuple[ActionKind, ...]] = {
    RULE_WORDLIST_BLACKLIST: (ActionKind.RECALL,),
    RULE_WORDLIST_DANGER: (ActionKind.RECALL, ActionKind.MUTE),
}

#: 需要「固定禁言时长」而不是"按违规次数递增"的规则。
#:
#: 危险词是用户明确要的"直接禁言，时长可设置"（固定值）；黑名单词只注入撤回，
#: 不在表里 ⇒ 两者的禁言时长规则**不会互相打架**。
FIXED_MUTE_RULES: frozenset[str] = frozenset({RULE_WORDLIST_DANGER})


__all__ = [
    "RULE_LLM",
    "RULE_WORDLIST",
    "DIRECT_CHANNEL_ACTIONS",
    "DIRECT_CHANNEL_RULES",
    "FIXED_MUTE_RULES",
    "RULE_WORDLIST_BLACKLIST",
    "RULE_WORDLIST_DANGER",
]
