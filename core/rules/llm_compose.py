"""「送审前先组装」的那点逻辑 —— 系统提示词怎么拼、用哪个模型。

从 :mod:`core.rules.llm` 拆出：规则本体已因提示词结构涨到接近 260 行预算，
而「拼提示词」与「选模型」本就是**独立职责**（它们只决定"送什么"，
不参与"判什么"）。按项目纪律 —— **逻辑膨胀要拆分，不抬预算**。

系统提示词由**两类片段**拼成（2026-10-04 按用户要求拆开）：

* **框架段** —— 安全规则 / 输出格式 / 字段说明。
  它只规定「**怎么答**」（JSON 长什么样、待审内容里各标记是什么），
  **不规定「什么算违规」**。
  内置即 :mod:`core.rules.llm_spec` 里那三段；用户在
  ``advanced.prompt_full_override`` 里写了自己的，就整段替换框架段
  （见 :func:`_framework_blocks`）。
* **判定要求段** —— 「什么算违规」。**始终**来自「每群一份配置」的
  ``judge_system_prompt``（全局兜底 → 内置默认），见 :func:`_criteria`。

**两段在送审时拼接**，顺序为：
框架段（安全规则 → 输出格式 → 字段说明）→〔上下文 / 从严〕→ 判定要求段 → 结尾提醒。

为什么要拆开（用户 2026-10-04 原话）：

> 「那个设置框子填的是系统提示词，要求定义了各个分段是什么东西，然后要输出什么
>   JSON 格式，但那个段不应该定义什么是违规，什么时候违规是分群提示词，
>   实际送审的时候应该把这两段拼接起来。」

改造**之前**的行为是：``prompt_full_override`` 非空就 ``return override``，
把分群提示词**整段丢弃**，且界面上没有任何提示 —— 属静默失效（详见 CHANGELOG）。

本模块对外提供三个函数，``llm.py`` 直接调用并再导出（调用方一行都不用改）：

* :func:`_system_prompt` —— 固定顺序的系统提示词；
* :func:`pick_provider` —— 带图时用审图模型、否则用主判定模型；
* :func:`has_images` —— 本条消息是否带图。

文案本身在 :mod:`core.rules.llm_spec`（那里是唯一来源）；这里只负责**拼装**。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .. import keys
from .llm_spec import (
    CONTEXT_SUFFIX,
    DEFAULT_SYSTEM_PROMPT,
    ESCALATION_SUFFIX,
    FIELD_GUIDE,
    OUTPUT_FORMAT,
    SECURITY_REMINDER,
    SECURITY_SUFFIX,
)


def _full_override(settings: Any) -> str:
    """用户自己写的**框架段**（``advanced.prompt_full_override``）。

    用户 2026-10-03：「我要求这里全部都由我控制。」
    2026-10-04 收敛范围：他能接管的只是**框架段（怎么答）**，
    **不是判定标准（什么算违规）** —— 后者归分群提示词，永不被它挤掉。

    非空时返回它 —— 调用方据它**替换框架段**（而不是替换整个系统提示词）。
    读配置失败一律返回空串：绝不因为读配置出错而改变送审内容。
    """
    if settings is None:
        return ""
    try:
        return str(settings.get_str(keys.ADV_PROMPT_FULL_OVERRIDE, "") or "").strip()
    except Exception:
        return ""


def _framework_blocks(settings: Any) -> list[str]:
    """**框架段**：只讲「怎么答」，不讲「什么算违规」。

    用户填了 ``advanced.prompt_full_override`` 就用他那份整段替换；
    否则用内置三段（安全规则 / 输出格式 / 字段说明）。

    ⚠️ 判定标准**不在**这里 —— 它在 :func:`_criteria`，无论本函数返回什么，
    判定要求段都会被追加。这正是"两段拼接"的落点。
    """
    override = _full_override(settings)
    if override:
        return [override]
    return [SECURITY_SUFFIX, OUTPUT_FORMAT, FIELD_GUIDE]


def _framework_prompt(settings: Any) -> str:
    """框架段的纯文本（供面板预填 / 展示用）。

    与 :func:`_system_prompt` 的差别：这里**不含**判定要求段与结尾提醒 ——
    它们由插件恒追加，不属于用户可编辑的那一段。
    """
    return "\n\n".join(block for block in _framework_blocks(settings) if block)


def _criteria(settings: Any, policy: Any) -> str:
    """**判定要求段**：「什么算违规」。

    取值优先级（与"每群一份配置"的语义一致）：

    1. ``policy.judge_system_prompt`` —— 本群配置（**正常路径**）；
    2. 全局 ``judge_system_prompt`` —— 只在没有策略快照时兜底（单测 / 直连）；
    3. :data:`DEFAULT_SYSTEM_PROMPT` —— 内置默认。

    ⚠️ 这一段**不受** ``prompt_full_override`` 影响。改造前它会被 override 整段丢弃，
    表现为"界面里配了分群提示词、实际一个字都没送出去"。
    """
    base = str(getattr(policy, keys.JUDGE_SYSTEM_PROMPT, "") or "").strip()
    if not base:
        base = str(_str_setting(settings, keys.JUDGE_SYSTEM_PROMPT, "") or "").strip()
    if not base:
        base = DEFAULT_SYSTEM_PROMPT
    return base


def _system_prompt(
    settings: Any,
    *,
    policy: Any = None,
    with_context: bool = False,
    escalated: bool = False,
) -> str:
    """拼出送给大模型的系统提示词 —— **顺序固定**（有测试用 index() 断言）。

    顺序（2026-10-04 按用户要求收敛为"两段拼接"）：

        框架段（安全规则 → 输出格式 → 字段说明）
        →〔上下文 / 从严〕
        → 判定要求段（"你的审核要求"，来自分群配置）
        → 结尾提醒

    * **框架段**（怎么答）用户可整段替换（:func:`_framework_blocks`）；
    * **判定要求段**（什么算违规）永不被替换（:func:`_criteria`），
      且放在**紧邻待审内容**的位置；
    * **结尾提醒恒追加** —— 抗注入的"首尾呼应"，属底线，不参与接管。
    """
    blocks: list[str] = _framework_blocks(settings)

    if with_context:
        # 字段本身（context_violations）已在框架段的 OUTPUT_FORMAT 里 ——
        # 只有「哪几条算参与」的语义随上下文变化，才需要条件追加。
        blocks.append(CONTEXT_SUFFIX)
    if escalated:
        blocks.append(ESCALATION_SUFFIX)

    blocks.append(_criteria(settings, policy))  # 判定标准：永远在
    blocks.append(SECURITY_REMINDER)  # 结尾最短提醒（首尾呼应）

    # 段落之间由这里统一用空行分隔 —— 各段常量**不带**前导空行，
    # 因此"常量原样出现在结果里"是一条可以直接断言的契约（见结构测试）。
    return "\n\n".join(block for block in blocks if block)


def has_images(materials: Any, vision_images: Sequence[str]) -> bool:
    """本条消息是否**带图**。

    两个判据任一成立即算：真的送出去的图（``vision_images``）或图片槽位
    （``image_slots`` / ``image_hashes``）。为什么不能只看前者：图下载 / 解码失败时
    ``vision_images`` 为空，但那条消息**确实带图** —— 用审图模型更符合直觉。
    取不到材料时一律当"不带图"，绝不因为读材料失败而误用审图模型。
    """
    if vision_images:
        return True
    if not isinstance(materials, Mapping):
        return False
    if materials.get("image_slots"):
        return True
    return bool(materials.get("image_hashes"))


def pick_provider(policy: Any, *, has_images: bool) -> str:
    """选本次判定要用哪个模型。

    用户诉求原话：
    > 「允许配一个专用审图模型允许我在必要时启用，为了降低成本我可能降低主模型的
    >   智能程度。审文字很好，但是图不一定足够能力。」

    所以规则是：

    * 本条消息**带图**且配了 :data:`keys.VISION_PROVIDER_ID` → 用**审图模型**；
    * 否则一律用 :data:`keys.JUDGE_PROVIDER_ID`（现有行为）。

    注意这**不会多花一次调用**：同一句 ``llm.chat`` 里按图片有无换 provider，
    纯文本消息（``has_images=False``）绝不会走到审图模型分支。
    """
    judge = str(getattr(policy, keys.JUDGE_PROVIDER_ID, "") or "").strip()
    if not has_images:
        return judge
    vision = str(getattr(policy, keys.VISION_PROVIDER_ID, "") or "").strip()
    # 审图模型留空 = 跟随主模型（不是"不判定"）—— 与配置项说明一致。
    return vision or judge


def configured_chain(policy: Any) -> tuple[str, ...]:
    """**用户配的**降级链原文（保序去重、丢掉空项）。

    单独留一个"原样取配置"的函数，是为了让 :func:`fallbacks_of` 的裁剪逻辑
    （见下面的审图分支）**不污染**"用户到底配了什么"这个事实 ——
    面板、日志、邮件都要能如实回答"你配的是哪几个"，哪怕本次没用到它们。
    """
    raw = getattr(policy, keys.JUDGE_FALLBACK_PROVIDERS, ()) or ()
    if isinstance(raw, str):
        # 容忍"没走解析器"的直连场景（单测 / 手工构造策略）：按分隔符拆。
        raw = [part for part in raw.replace(";", ",").replace("\n", ",").split(",")]
    out: list[str] = []
    for item in raw:
        key = str(item or "").strip()
        if key and key not in out:
            out.append(key)
    return tuple(out)


def fallbacks_of(
    policy: Any, *, primary: str = "", has_images: bool = False
) -> tuple[str, ...]:
    """本次调用要交给端口的**降级候选链**（有序，顺序即优先级）。

    用户 2026-10-05 原话：

    > 「允许我在审核模型里配多个审核模型，然后按自动降级策略选择，
    >   比如说 A、B、C、D 四个模型，然后按我要求的顺序去调用它们，
    >   只有这个超时之后才去调用下一个，以便我始终用最便宜的模型。」

    三条判据：

    1. **保序**：``_parse_providers`` 已保序去重，这里再剔掉与首选重复的项
       （链首就是首选，重复一次等于白打一次请求）。
    2. **空 = 不降级**：没配就是空元组，端口行为与改造前逐字相同。
    3. ⚠️ **带图走"专用审图模型"时不降级** —— 这一条是刻意的，理由：

       降级链里配的是**判定（文本）模型**，而本条消息带图。把图降级给一个
       不支持视觉的模型，有两种结局：要么它报错（那还好，会走到"全部失败"
       并如实报告"未判定"），要么它**默默忽略图片**只判文字 ——
       后者会让一条"只靠图才违规"的消息被判成合规，而界面上看不出任何异常。

       这正是本项目最不能接受的那类失效（**"展示了但没用"**）。
       所以宁可"未判定"（会被计数、会告警、会被看到），也不"只看了文字
       却当成看过了图"。需要给审图模型配备用时，请把它配成
       ``judge_provider_id``（即不单独设 ``vision_provider_id``），
       这样整条链都由你指定的顺序管。
    """
    chain = configured_chain(policy)
    if not chain:
        return ()
    key = str(primary or "").strip()
    if has_images:
        judge = str(getattr(policy, keys.JUDGE_PROVIDER_ID, "") or "").strip()
        if key and key != judge:
            # 首选是"专用审图模型"（不是判定模型）⇒ 不把文本链挂上去。
            return ()
    return tuple(item for item in chain if item != key)


def _str_setting(settings: Any, path: str, default: str) -> str:
    if settings is None:
        return default
    return settings.get_str(path, default)


__all__ = [
    "_criteria",
    "_framework_blocks",
    "_framework_prompt",
    "_str_setting",
    "_system_prompt",
    "configured_chain",
    "fallbacks_of",
    "has_images",
    "pick_provider",
]
