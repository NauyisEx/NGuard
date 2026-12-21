"""群内命令：**引用一条消息 → 撤回它**。

用户 2026-10-06 的要求：

> 「群守卫引用某条消息撤回功能，直接引用某条消息，然后发送群守卫撤回，
>   即会撤回该消息。」

### 这条链路里最关键的一件事（查证后才发现）

引用元素里能拿到的是 ``REFIDX_…``（**可引用 ID**），而**撤回**要的是
``ROBOT1.0_…``（**平台下发的消息 ID**）—— **两者不通用**，平台也没有
"按可引用 ID 撤回"的接口。

好在落盘时两列同属一行（``raw_messages.quote_ref`` 与 ``.message_id``），
所以链路是：**引用里的 REFIDX → 本地反查那一行 → 取它的 message_id → 撤回**。
（若直接拿 REFIDX 去撤回，平台必然拒绝，而用户只会看到一句"失败了"。）

### 两条平台边界（都在这里如实处理）

1. **撤回他人消息要求机器人是群管理员**（官方原文见
   ``docs/PLATFORM-CAPABILITY.md`` 6.1）；非管理员只能撤自己的 ——
   平台会拒，本命令按 ``permission_denied`` 给可操作的解释。
2. **撤回窗口**：官方文档写着「发送超过 **2 分钟**的消息不可撤回」，
   并给了专用错误码 ``40064004``。本插件**曾经**据此在本地就把
   超窗的撤回拦掉（连请求都不发）。

   ⚠️ **2026-10-06 实测推翻了这条本地拦截** —— 见
   :data:`features.moderation_common.RECALL_WINDOW_SECONDS` 上方的实测表：
   **150 秒**的全新消息、**5702 秒（1.58 小时）**的旧消息，平台都回了 ``ok``，
   而**形态非法的 ID** 会被明确拒掉（对照组）。

   ⇒ 所以现在**不再本地预判**：一律真的发一次请求，**以平台的话为准**。
   平台若真拒绝，会回 ``40064004`` ⇒ 归成 ``expired`` ⇒ 用下面那一句短回执。
   宁可多发一次请求，也不要**拿文档当事实**地替平台做决定：
   拦掉的会恰恰是平台本来允许的撤回（用户原来的抱怨正是"撤不了"）。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from core.collect_quote import QK_OPAQUE, own_text_of, quote_ref_fingerprint
from core.commands import CommandContext
from core.log import get_logger
from core.models import CODE_EXPIRED
from features.moderation_common import (
    RECALL_CODE_HINT,
    failure_text,
    group_of,
    mark_recalled,
    port_or_reply,
    text_of,
)

_log = get_logger()

#: 送审渲染里**附件标签**的形态（与 ``core/compose.py`` 的 ``_label`` 同源）。
#:
#: ★ 为什么比对前要剥掉它（2026-10-17 生产复现）：图片 / 视频 / 语音 / 文件这类消息
#: 落盘时是 ``[图片] 文件名``（见 ``core/compose.py`` 的 ``_label`` + ``{filename}``），
#: 而引用里带回来的「被引用那条的正文」是**裸文件名**（``core/collect_nested.py``
#: 把附件渲染成裸 ``filename`` / ``asr_text``）⇒ **两边形态不一致**。
#: ``own_text_of`` 只切 ``[引用内容]`` 尾巴、**不剥**这类前缀，于是图片消息在
#: 「按内容反查」退路里**永远比不中** —— 粗筛（``instr(rendered, needle)``）明明命中了
#: 候选、却被这一步精确比对全剔掉，用户看到的是「引用的这条消息查不到记录」。
#:
#: ⚠️ 只剥**开头**的那一组**确定的渲染标签**，**不**剥正文里出现的普通方括号词
#: （例如 ``[表情]`` —— 它不是本仓的渲染标签），也**不**在字符串中间剥：
#: 中间剥会把"正文里恰好含 ``[图片]`` 的两条文本消息"从"唯一命中"变成"多条"
#: （安全但退化了既有能力）。开头锚定既覆盖本次的图片（纯图渲染就是 ``[图片] 名``），
#: 又对纯文本的既有行为零影响。
_RENDER_ATTACH_LABEL_RE = re.compile(r"^\[(?:图片|视频|语音|文件|附件|语音转写)\]\s*")


def _normalize_for_compare(text: Any) -> str:
    """把「按内容反查」比对的**任一边**归一到同一形态：剥附件渲染标签，再 strip。

    ★ 归一化必须**成对做**（2026-10-17）：只归一一边 = "看起来修好了"，
    反而会让本该零命中的场景凭空命中。所以调用方对 ``rendered`` 侧与 ``text`` 侧
    **过同一个函数**。

    ⚠️ 判据强度**不变**：仍然是「归一后的**整串完全相等**」，**不是**"包含即命中"
    —— 后者会把「同名消息多条」从"问用户"退化成"撤错"（撤回不可逆，本项目明写的纪律）。
    归一化只消掉**渲染层造成的形态差**，不放松"唯一命中"。
    """
    return _RENDER_ATTACH_LABEL_RE.sub("", str(text or "")).strip()

#: 没引用任何消息时的提示（给"下一步怎么做"，不是"失败了"）。
_NO_QUOTE_HINT = (
    "没看到你引用了哪条消息。用法：**先引用那条消息，再发这条命令**。\n"
    "  （在 QQ 里长按那条消息 → 引用 → 输入「群守卫撤回」→ 发送）"
)

#: 引用里的标识在本机器人落盘记录中找不到时的提示。
#: **能力边界**：只能撤回"机器人见过并记下来"的消息。
#:
#: ⚠️ 归因必须准确（2026-10-09 修）。旧文案写的是
#: 「可能原因：那条消息发出时机器人不在线 / 不在群里，或记录已被清理」——
#: 而当时**真实**的头号原因根本不在那三条里：被 `CacheGate`（复读去重 /
#: 同图）与 `ExemptionGate`（免审）在**分发层**拦下的消息**从来没落盘**
#: （已修，见 ``core/raw_sink.py``）。用户看到一句归错因的提示，
#: 只能判成"这功能有 bug"——**检测是对的，是告知链路说不清**。
#: 同时补上"下一步"：面板能按内容找到那条并撤回，别让用户卡在死路上。
_QUOTE_UNKNOWN_HINT = (
    "引用的这条消息**查不到记录**，拿不到它的消息 ID，无法撤回。\n"
    "可能原因：那条消息到达时机器人不在线 / 还没进这个群，或它已被清理掉。\n"
    "ℹ️ 平台不提供「按引用反查消息」的接口，只能查我自己存过的消息。\n"
    "下一步：到「操作台 → 原始记录」页按内容找到那条，点它那一行的「撤回」。"
)

#: **引用了、但平台这次没给可反查的标识**（例如 ``TMP_…``）时的提示。
#:
#: ★ 为什么必须与 :data:`_NO_QUOTE_HINT` **分开**（2026-10-12 用户实测）：
#: 旧代码只有"有标识 / 无标识"两态，于是把"**引用了、但平台没给可反查的标识**"
#: 和"**根本没引用**"混成同一句「没看到你引用了哪条消息」——
#: 用户明明引用了，却被告知"你没引用"，他会去反复检查自己的操作，
#: **而问题根本不在他那儿**。归因错误的提示比没有提示更糟。
#:
#: 同时**不许**把"查不到记录"那套（可能原因：记录被清理 / 机器人当时不在场）
#: 用在这里 —— 那不是真实原因：这条引用**压根没有可用的标识**，
#: 拿它去查任何记录都注定查不到。原因说错，下一步就会指错。
_QUOTE_UNUSABLE_HINT = (
    "引用的这条消息，**平台这次没有给出可反查的标识**，按引用撤回用不了。\n"
    "{extra}"
    "下一步：到「操作台 → 原始记录」页按内容找到那条，点它那一行的「撤回」。"
)

#: 退路（按正文反查）也试过、但没能唯一匹配到时，补的那一句 —— **不许省**：
#: 用户需要知道"机器人已经尽力找过了"，否则他会以为我们只会说"撤不了"。
_ALSO_TRIED_BY_CONTENT = "（也按它的**正文**在本地记录里找过，没能唯一匹配到。）\n"

#: **匹配到不止一条**时的**询问**文案（用户 2026-10-12/13 定的口径）。
#:
#: ★ 为什么是"问"而不是"直接撤"：撤回**不可逆**，撤错等于删掉别人正常的话。
#: 为什么是"问"而不是"直接拒绝"：用户判断"引用别人消息 + 再发一模一样文字"本就少见，
#: 拒绝会让**那一条永远撤不掉**；问一句的成本只是多一条群消息。
#:
#: ★ 2026-10-13 改口径：**问的是"要不要把这几条内容相同的全撤掉"**，不是"要不要撤最近那条"。
#: 用户原话：「用户回答确认之后，就不止撤一条，把相同的全撤了」。
#: 旧口径的后果很具体：确认后只撤最新那条，**其余同名消息还在库里** ⇒
#: 下次反查又命中它们，用户看到的是"我确认过了，怎么还说匹配到多条"。
#:
#: ⚠️ 这里**曾经**还有一个同名常量（旧文案：只说"匹配到 N 条、去面板撤"）。
#: 它与本定义同时存在时，Python 里**后定义者赢** ⇒ 旧文案连同它的注释一起是死代码，
#: 而两条注释对"要不要问用户"的说法**互相矛盾**（旧注释是"必须拒绝"）——
#: 正是本项目记的"注释说要 A、代码永远做 B"那类噪声。
#: 已删掉旧的那一份；并给静态检查补了「模块级同名覆盖」这一项（原先只查类体与 JS）。
_QUOTE_AMBIGUOUS_HINT = (
    "引用的这条消息，本地记录里**{n}**（最近的一条是 {at}）。\n"
    "要**把这几条内容相同的都撤掉**吗？回「群守卫撤回 确认」我就全撤（{ttl} 秒内有效）；"
    "不想撤就不用理我。\n"
    "（为什么要问：撤回不可逆，这里头可能有别人正常说过的话。）"
)

#: 收到「群守卫撤回 确认」但**没有待确认的撤回**（没问过 / 已过期 / 已经撤过）。
_NO_PENDING_HINT = (
    "现在没有等待确认的撤回。\n"
    "用法：**引用那条消息**，再发「群守卫撤回」；\n"
    "若本地有同名多条，我会问你要不要撤，你回「群守卫撤回 确认」即可。"
)

#: **候选多到检索上限**、且一条都没能精确对上时。
#:
#: ⚠️ 这一档存在的理由（2026-10-12 用户追问逼出来的）：检索上限是**性能参数**、不是判据。
#: 若把被截断的结果当"只有一条"就可能撤错。所以这里**如实说"内容太常见、判不了"**。
_QUOTE_TOO_MANY_HINT = (
    "引用的这条消息内容**太常见**（相同的消息多到无法可靠判定是哪一条）——\n"
    "**不替你猜**（撤错比撤不了严重得多）。\n"
    "下一步：到「操作台 → 原始记录」页按**时间**找到那条，点它那一行的「撤回」。"
)

#: 待确认的撤回：``(群, 发送者) → (登记时刻, 候选列表, 是否被检索上限截断)``。
#:
#: 只存**候选的标识与时间**，**不存正文** —— 不把群里的话在我们这边再留一份。
#: TTL 与条数上限都有：长跑不会无界增长（本项目"缓存必须有界"的纪律）。
#:
#: ★ 2026-10-13 改：候选**整批**留着、确认后**全部撤回**（用户定的）。
#: 旧版只留"最新那条"（``rows[0]``），于是确认之后仍有一条同名消息留着 ——
#: 用户看到的就是"我按提示确认了，下次又说匹配到多条"。
#: 「是否截断」一并记住：回执里要如实说"可能还有更早的"，且**不许**把上限当判据。
_PENDING_TTL_SECONDS = 180.0
_PENDING_MAX = 32
_pending_recalls: dict[tuple[str, str], tuple[float, list[dict[str, Any]], bool]] = {}


def _fmt_hhmmss(at: Any) -> str:
    """把 epoch 秒转成本机时区的 ``HH:MM:SS``。

    询问文案里给用户一个**可核对的锚点**（"最近的一条是 23:07:04"），
    没有它用户只能凭"最近"两个字决定要不要撤 —— 那是把风险推给用户却又不给他依据。
    """
    try:
        return datetime.fromtimestamp(float(at or 0)).strftime("%H:%M:%S")
    except Exception:
        return "（时间未知）"


def _remember_pending(
    group: str,
    sender: str,
    ctx: CommandContext,
    rows: list[dict[str, Any]],
    saturated: bool = False,
) -> None:
    """登记"待确认"，并顺手清掉过期的（不额外开后台任务）。"""
    now = float(getattr(ctx, "now", 0.0) or 0.0)
    for key in [k for k, (stamp, _r, _s) in _pending_recalls.items()
                if now - stamp > _PENDING_TTL_SECONDS]:
        _pending_recalls.pop(key, None)
    if len(_pending_recalls) >= _PENDING_MAX:
        #: 满了就丢最早登记的那个（本功能是"几秒内的人工确认"，丢老的自然）
        oldest = min(_pending_recalls, key=lambda k: _pending_recalls[k][0])
        _pending_recalls.pop(oldest, None)
    _pending_recalls[(group, sender)] = (now, list(rows), bool(saturated))


def _take_pending(
    group: str, sender: str, ctx: CommandContext
) -> tuple[list[dict[str, Any]], bool] | None:
    """取**并消费**该 (群, 人) 的待确认候选；无 / 过期返回 ``None``。

    返回 ``(候选整批, 是否被检索上限截断)``。
    """
    key = (group, sender)
    entry = _pending_recalls.get(key)
    if not entry:
        return None
    stamp, rows, saturated = entry
    now = float(getattr(ctx, "now", 0.0) or 0.0)
    if now and stamp and (now - stamp) > _PENDING_TTL_SECONDS:
        _pending_recalls.pop(key, None)
        return None
    _pending_recalls.pop(key, None)
    #: ★ 返回**整批**（不是 `rows[0]`）—— 用户 2026-10-13 定：确认之后把相同的**全撤了**。
    #: 旧版只回最新那条，导致"撤过之后库里还留着同样的几条"，
    #: 而按正文反查会继续把它们匹配出来 ⇒ 用户看到"确认了还是说匹配到多条"。
    if not rows:
        return None
    return list(rows), saturated


def _is_confirm(ctx: CommandContext) -> bool:
    """这条命令是不是**确认**形态（``群守卫撤回 确认``）。

    用与识别层**同一套**切分（``argument_tokens``），不自己再写一遍 ——
    两套切分迟早漂移，而漂移的表现是"用户按提示回了确认，机器人却不认"。
    """
    from core.commands import argument_tokens

    tokens = argument_tokens(
        text_of(ctx), RecallQuotedCommand.name, *RecallQuotedCommand.aliases
    )
    return "确认" in tokens

#: 那条记录里没有消息 ID（v0.45.0 之前的记录不带，或平台没下发）。
_QUOTE_NO_ID_HINT = (
    "这条记录里没有可用于撤回的「消息 ID」，无法撤回。\n"
    "可以改用「操作台 → 撤回一条消息」：到「原始记录」页找到那条，"
    "点它那一行的「撤回」按钮。"
)


class RecallQuotedCommand:
    """`群守卫撤回` —— 撤回**被引用的那条**消息。**仅管理员。**"""

    name = "群守卫撤回"
    command_group = "群成员管理"
    command_group_order = 35
    command_order = 10
    aliases = ("群守卫撤回消息",)
    admin_only = True
    pattern = None
    #: 参数语法：只允许关键字「确认」（多条同名时的人工确认，见下）。
    #: ⚠️ 不声明的话 `群守卫撤回 确认` 会被识别层判成"不像命令" ⇒ 落到审查通道，
    #: 用户会看到"没识别到命令"—— 一个我们自己造出来的死路。
    arg_words = ("确认",)
    help = "用法：引用一条消息，再发「群守卫撤回」—— 撤回被引用的那条"
    detail = (
        "**先引用那条消息，再发「群守卫撤回」**，机器人就会撤回它。\n"
        "**同名多条时**：本地记录里若有**多条内容完全相同**的消息，机器人**不会替你猜**，\n"
        "会回一句「要撤最近这条吗」—— 你回「群守卫撤回 确认」它才动手。\n"
        "两条平台限制（都绕不过）：\n"
        "  · 能不能撤回由**平台**判定 —— 它若认为太久了会直接拒绝，"
        "那时回执会说「超出平台撤回时限」；\n"
        "  · 撤回**别人**的消息要求机器人是**群管理员**（撤自己的则不需要）。\n"
        "引用之后直接发命令即可，不用 @机器人、也不用加 /。\n"
        "\n"
        "ℹ️ 官方文档写过「超过 2 分钟不可撤回」，但 2026-10-06 实测**没有被强制**\n"
        "（150 秒、甚至 1.58 小时的消息都撤成功了）。所以这里不会提前替你拒 ——\n"
        "**先试，撤不动再由平台说原因**。\n"
    )
    examples = (
        "群守卫撤回",
        "群守卫撤回 确认",
    )

    async def run(self, ctx: CommandContext) -> str:
        try:
            return await self._run(ctx)
        except Exception as exc:
            # 命令层是用户直接入口，一次异常在群里就是"机器人不理人"——绝不外泄
            _log.warning("[N-Guard] 群守卫撤回执行异常：%s", type(exc).__name__)
            return "撤回失败：内部错误，请检查插件日志。"

    async def _candidates_by_content(
        self, ctx: CommandContext, store: Any, group: str, text: str
    ) -> tuple[list[Any], bool]:
        """按「被引用那条的**正文**」反查候选。

        返回 ``(候选, 是否被检索上限截断)``——**只返回候选，不做判断**。
        截断为真时调用方**必须**把它当独立一档处理（问用户 / 如实说明）：
        检索上限不是判据（见方法内的说明）。

        两关过滤：
        1. 存储层用 ``instr(rendered, 正文)`` 粗筛（同群 / 早于当前这条 / 有消息 ID /
           **未撤回**）；
        2. 这里再用 :func:`core.collect_quote.own_text_of` 取"**它自己的**正文"，
           两边都过 :func:`_normalize_for_compare`（剥掉附件渲染标签）后**整串相等**
           —— 粗筛会把"引用块里恰好也含这段话"的行带进来，必须剔掉，
           否则会把**别人的**消息当成目标（撤错）。
           ★ 成对归一（2026-10-17）：库里的图片是 ``[图片] 文件名``、引用里带回来的是
           **裸文件名**，不归一两边就**永远比不中**（本次生产缺陷）；只归一一边则相反地
           会凭空命中。判据仍是"整串相等"，不是"包含即命中"。
        """
        finder = getattr(store, "find_quoted_message_by_content", None)
        if not callable(finder):
            return []
        not_after = float(getattr(ctx.envelope, "timestamp", 0.0) or 0.0) or float(
            getattr(ctx, "now", 0.0) or 0.0
        )
        try:
            rows = await finder(group_ref=group, text=text, not_after=not_after)
        except Exception as exc:
            _log.warning("[N-Guard] 群守卫撤回：内容反查失败 %s", type(exc).__name__)
            return []
        #: ★ **成对归一**（2026-10-17）：``text``（引用里带回来的被引用正文）与
        #: ``own_text_of(rendered)``（库里那行的自己正文）过**同一个**函数再比整串。
        needle = _normalize_for_compare(text)
        matched = (
            [
                r
                for r in (rows or [])
                if _normalize_for_compare(own_text_of(r.get("rendered"))) == needle
            ]
            if needle
            else []
        )
        #: ⚠️ **候选被检索上限截断时不许当"只有一条"用**（2026-10-12 用户提问逼出来的）：
        #: 存储层取的是"最近 N 条含这段文字的行"，**N 是检索上限、不是判据** ——
        #: 取回条数正好等于上限，说明"还有更早的没看到"，
        #: 此时哪怕唯一命中也不可信（用户引用的可能就是那条更早的）。
        #: ⇒ 显式上报"被截断"，由上层拒绝并说清原因。
        limit = int(getattr(store, "CONTENT_LOOKUP_LIMIT", 0) or 0)
        saturated = bool(limit and len(rows or []) >= limit)
        if saturated:
            _log.info(
                "[N-Guard] 群守卫撤回：按正文反查的候选达到检索上限 %d ⇒ 判为不可确定", limit
            )
        if matched and not saturated:
            _log.info(
                "[N-Guard] 群守卫撤回：按正文反查命中 %d 条 —— %s",
                len(matched),
                "唯一，用它撤回" if len(matched) == 1 else "多条 ⇒ 先问用户要不要全撤",
            )
        return matched, saturated

    async def _run(self, ctx: CommandContext) -> str:
        group = group_of(ctx)
        if not group:
            return "本命令只能在群里使用。"

        # 被引用消息的标识由采集层从引用元素里尽力提取。
        # ⚠️ 它拿到的是 `REFIDX_…`（可引用 ID），**不是**撤回要用的 `ROBOT1.0_…`。
        quoted = str(getattr(ctx.envelope, "quoted_message_id", "") or "").strip()
        kind = str(getattr(ctx.envelope, "quoted_ref_kind", "") or "")
        #: 被引用那条的**正文**（用于退路反查，见下）。
        #: 用**验证层算好的**那一个（优先级：msg_elements 两形态 ＞ parallel_message）。
        #: 命令层不再自己推一遍 —— '同一个值两条路径' 今天已经栽过一次（识别层/执行层）。
        quoted_text = str(getattr(ctx.envelope, "quoted_target_text", "") or "")

        #: ★ **"压根没引用"要先判**（2026-10-13 回归修复）：
        #: 这条早退必须在"存储是否就绪"之前 —— 否则用户只是没引用消息，却被告知
        #: 「存储未就绪」（与他做的事毫无关系）。既有测试 `e2e_moderation_commands.py`
        #: 当场抓住了这个回归：**归因错误 + 指令错误**比"没功能"更糟。
        if not quoted and not quoted_text and kind != QK_OPAQUE and not _is_confirm(ctx):
            return _NO_QUOTE_HINT

        sender = str(getattr(ctx.envelope, "sender_ref", "") or "")

        # ---- ① 人工确认分支：用户回「群守卫撤回 确认」--------------------------
        #: 只有**问过**（多条同名）才会有待确认项；没有就问一次"没有待确认"。
        #: 这里**消费**掉它 —— 确认只能用一次，避免误触重复撤回。
        #:
        #: ★ 2026-10-13 改：确认之后**把这一批内容相同的全撤掉**（用户定的口径）。
        #: 旧版 `_take_pending` 只回最新那条 ⇒ 撤完还剩几条同名消息在库里。
        #:
        #: ★ 位置：**必须在"存储是否就绪"检查之前**（2026-10-13）。
        #: 候选是上一轮**已经查好放在内存里**的，撤回本身也不需要存储；
        #: 放在存储检查之后就成了一种归因错误 —— 用户明明在按提示确认，
        #: 却被告知「存储未就绪」（与他做的事毫无关系）。
        #: （同一天早些时候刚为"压根没引用"踩过同一个坑，见上面那条注释。）
        if _is_confirm(ctx):
            taken = _take_pending(group, sender, ctx)
            if taken is None:
                return _NO_PENDING_HINT
            pending, saturated = taken
            port, why = port_or_reply(ctx)
            if port is None:
                return why
            return await self._recall_batch(ctx, port, group, pending, saturated)

        store = (getattr(ctx, "services", None) or {}).get("store")
        finder = getattr(store, "find_quoted_message", None) if store is not None else None
        if not callable(finder):
            return (
                "存储未就绪，无法按引用反查消息。\n"
                "可以先到「原始记录」页找到那条，用它的「撤回」按钮。"
            )

        row = None

        #: 拿得到**可反查**标识时才走标识路径；``TMP_…`` 那种走它注定查不到，直接跳过。
        if row is None and quoted and kind != QK_OPAQUE:
            try:
                row = await finder(group_ref=group, quote_ref=quoted)
            except Exception as exc:
                _log.warning("[N-Guard] 群守卫撤回：反查失败 %s", type(exc).__name__)
                row = None
            if not row:
                # 留痕：把**引用标识的指纹**记下来（不回显整串，见 quote_ref_fingerprint）。
                # 少了这一行，"查不到"这件事事后完全无从复核 —— 那正是本项目
                # 反复强调的"告知链路必须能自证"（2026-10-09 用户报"老是说找不到"，
                # 而旧代码在这条路径上**一个字节都没留**，只能靠翻库猜）。
                _log.warning(
                    "[N-Guard] 群守卫撤回：引用的可引用 ID 不在本地记录里"
                    "（指纹=%s 群=%s…）—— 该消息未落盘，或记录已被清理",
                    quote_ref_fingerprint(quoted),
                    group[:12],
                )

        # ---- 退路：按「被引用那条的正文」在本地反查（2026-10-12 用户提议）----------
        #: 平台对"本身是引用消息"的那些只给临时标识 ``TMP_…``（实测 104/109 例），
        #: 标识路径必然查不到；但报文里**带着被引用那条的正文**，可以按正文反查。
        #: ⚠️ **唯一命中才直接动手**；**多条** ⇒ 先问用户（问的是"要不要把这些都撤掉"，
        #: 用户 2026-10-13 定；确认后由 :meth:`_recall_batch` 全部撤回）；
        #: 0 条 / 候选被上限截断 ⇒ 如实说清楚、给下一步。
        #: 绝不"挑最近那条静默撤掉" —— **撤错（删掉别人正常的话）比撤不了严重得多**。
        tried_by_content = False
        if row is None and quoted_text:
            tried_by_content = True
            candidates, saturated = await self._candidates_by_content(
                ctx, store, group, quoted_text
            )
            if len(candidates) == 1 and not saturated:
                #: 唯一命中 ⇒ **直接撤**（用户 2026-10-12 定：一条就直接撤）。
                row = candidates[0]
            elif len(candidates) >= 1:
                #: 多条（或候选被检索上限截断 ⇒ 可能还有更早的）⇒ **问用户**，不猜。
                _remember_pending(group, sender, ctx, candidates, saturated)
                newest = _fmt_hhmmss(candidates[0].get("at"))
                #: 条数要说**实话**：窗口被检索上限截断时，不能声称"只有 N 条"
                #: （那是拿上限当判据的另一种表现）。
                if saturated and len(candidates) == 1:
                    count_phrase = "至少有 1 条内容完全相同的（同名消息较多，可能还有更早的）"
                else:
                    count_phrase = f"有 {len(candidates)} 条内容完全相同的"
                return _QUOTE_AMBIGUOUS_HINT.format(
                    n=count_phrase, at=newest, ttl=int(_PENDING_TTL_SECONDS)
                )
            elif saturated:
                #: 一条都没精确对上、而候选又多到被截断 ⇒ 说不清，如实拒绝。
                return _QUOTE_TOO_MANY_HINT

        if row is None:
            if kind == QK_OPAQUE:
                return _QUOTE_UNUSABLE_HINT.format(
                    extra=_ALSO_TRIED_BY_CONTENT if tried_by_content else ""
                )
            if not quoted:
                return _NO_QUOTE_HINT
            return _QUOTE_UNKNOWN_HINT

        message_id = str(row.get("message_id") or "").strip()
        if not message_id:
            return _QUOTE_NO_ID_HINT

        port, why = port_or_reply(ctx)
        if port is None:
            return why

        #: 撤回**一条**这件事由 :meth:`_recall_one` 独占实现 ——
        #: 单条路径与"确认后全撤"共用它（两条路各写一份必然漂移，
        #: 而漂移的症状是"确认撤的那批没留痕"，最难查）。
        outcome, detail, hint = await self._recall_one(ctx, port, group, row)

        if outcome == "ok":
            #: ⚠️ **只报成功，绝不回显被撤回的内容**（也不点名是谁发的）。
            #:
            #: 2026-10-06 用户报：「撤回消息就是不想群内看到，你还显示出来消息摘要是干什么」
            #:
            #: 第一版这里回的是 `✅ 已撤回被引用的那条消息（张三：那句话说…）` ——
            #: 本意是让管理员确认"撤对了"，但那**正好把要藏的东西又说了一遍**：
            #: 撤回的意义就是让它不再可见，而回执本身就是一条群消息，
            #: 所有人都看得到 ⇒ **等于没撤**（甚至更糟：撤回动作反而引人注意）。
            #:
            #: 同理**不报发送者**：管理员刚才就是引用着那条消息发的命令，
            #: 他本来就知道撤的是哪条；而在群里播报"谁的消息被撤了"
            #: 是在替群成员广播一件他自己未必想让大家都知道的事。
            #:
            #: 撤对了没有，管理员在客户端看得见（那条消息会变成"已撤回"）。
            #: **要确认的是"有没有撤成功"，那是这条回执的职责；不是"撤了哪条"。**
            return "✅ 已撤回引用的那条消息。"

        #: **平台**说超时了（错误码 ``40064004``）。这是唯一该出现"超时"字样的地方。
        #:
        #: 文案**极简**（用户 2026-10-06 要求：「撤回提醒不要搞这么复杂一长段，
        #: 直接写超出120秒消息无法撤回就行了」）。原先那条写了三行：
        #: 平台契约、被引用的这条过了多久、"群主在客户端也撤不了" ——
        #: 对一个**已经知道要撤回**的管理员来说，这些都不需要：
        #: 他要的就是"能不能撤"这一个答案。给多了反而要读三行才找到结论。
        #:
        #: ⚠️ 这里写「平台撤回时限」而**不是**「120 秒」：实测表明那个 120
        #:    并不是平台在执行的数字（见模块开头）。把一个**我们猜的**数字
        #:    写成平台的规矩，正是这一轮要改掉的毛病。
        if outcome == "expired":
            return "⏱ 超出平台撤回时限，消息无法撤回。"

        if outcome == "noid":
            #: 上面已经挡过一次；这里**必须**留一个分支 ——
            #: 否则走到底会输出"❌ 撤回失败："（空原因），那是一条**用户无法据此行动**的回执。
            return _QUOTE_NO_ID_HINT

        lines = [f"❌ 撤回失败：{detail}"]
        if hint:
            lines.append(hint)
        return "\n".join(lines)

    async def _recall_one(
        self, ctx: CommandContext, port: Any, group: str, row: dict[str, Any]
    ) -> tuple[str, str, str]:
        """撤回**一条**并留痕。返回 ``(结果, 说明, 提示)``。

        结果取值（**只有这四种**，调用方按它组文案）：

        * ``"ok"``      —— 平台**接受了**撤回请求（⚠️ 不等于"消息一定没了"，见模块口径）；
        * ``"expired"`` —— 平台明确回"超出撤回时限"（``40064004``）；
        * ``"failed"``  —— 其它平台拒绝 / 调用异常（``说明`` 里是原因，``提示`` 里是下一步）；
        * ``"noid"``    —— 这条记录没有可用的「消息 ID」，**压根没发请求**。

        ⚠️ 这里**不做**"已知超窗就直说、不发请求"的本地预检
        ------------------------------------------------------------------
        曾经有过（``if age > RECALL_WINDOW_SECONDS: return "⏱ 超出 120 秒…"``），
        2026-10-06 实测证明它**拦错了**：平台在 150 秒、1.58 小时上都接受撤回。
        详见 ``features.moderation_common.RECALL_WINDOW_SECONDS`` 上方的实测表。
        ⇒ 现在**不再预判**。理由不只是"文档数字不准"，还有更要紧的一条：
        本地预检给出的结论**用户无法复核** —— 他只会看到"撤不了"，
        而没有任何办法知道"其实平台是允许的"。真正试一次的代价是**一次 API 调用**；
        替平台做错决定的代价是**一条撤不掉的消息**（撤回往往是为了消除影响，晚了就来不及）。
        年龄仍然算出来传给端口：它对"平台要是拒绝了、怎么解释"有用，
        也便于日志里看清这次撤的是多久以前的东西。

        ⚠️ 留痕（:func:`features.moderation_common.mark_recalled`）只在 ``ok`` 时写。
        理由见那个函数：撤回过的东西不该再被"按正文反查"当成候选。
        """
        message_id = str(row.get("message_id") or "").strip()
        if not message_id:
            return "noid", "", ""
        at = float(row.get("at") or 0)
        now = float(getattr(ctx, "now", 0) or 0)
        age: float | None = None
        if at > 0 and now > 0:
            age = max(0.0, now - at)
        try:
            action = await port.recall(group, message_id, age)
        except TypeError:
            # 端口签名差异（老版本只有两个参数）：退化为不带年龄。
            # **不猜第三个参数的含义** —— 猜错会算错撤回窗口，那是个静默错误。
            try:
                action = await port.recall(group, message_id)
            except Exception as exc:  # noqa: BLE001
                #: 批量撤回时**不许让一条的异常掀掉整批**（前面撤成功的那些就白报了）。
                return "failed", f"调用异常（{type(exc).__name__}）", ""
        except Exception as exc:  # noqa: BLE001
            return "failed", f"调用异常（{type(exc).__name__}）", ""
        if bool(getattr(action, "ok", False)):
            await mark_recalled(getattr(ctx, "services", None) or {}, group, message_id)
            return "ok", "", ""
        if str(getattr(action, "code", "") or "") == CODE_EXPIRED:
            return "expired", "", ""
        detail, hint = failure_text(action, RECALL_CODE_HINT)
        return "failed", detail, hint

    async def _recall_batch(
        self,
        ctx: CommandContext,
        port: Any,
        group: str,
        rows: list[dict[str, Any]],
        saturated: bool,
    ) -> str:
        """确认之后**把这一批内容相同的全撤掉**（用户 2026-10-13 定的口径）。

        ★ 为什么要"全撤"而不是"撤最近那条"（用户原话）：
        「用户回答确认之后，就不止撤一条，把相同的全撤了」。
        旧口径只撤最新那条 ⇒ 其余同名消息**还在库里** ⇒
        下次"按正文反查"又命中它们，而它们**已经撤不掉了**（用户要的是那条内容消失，
        留几条同名消息在群里等于没解决问题）。

        ⚠️ 三条纪律，缺一不可：
        * **不回显被撤回的内容**（撤回的意义就是让它不再可见，而回执本身也是群消息）；
        * **不许谎报**：成功 / 超时 / 失败 / 没消息 ID **各自报数量**，
          一个都不许并进"成功"里（本项目最忌讳"看起来成功、实际少做了一部分"）；
        * **不许猜**：失败如实说是哪一类，不替平台圆场，也不静默重试。
        """
        ok = expired = failed = noid = 0
        detail = hint = ""
        for row in rows:
            outcome, why, how = await self._recall_one(ctx, port, group, row)
            if outcome == "ok":
                ok += 1
            elif outcome == "expired":
                expired += 1
            elif outcome == "noid":
                noid += 1
            else:
                failed += 1
                detail = detail or why
                hint = hint or how

        lines: list[str] = []
        if ok:
            lines.append(f"✅ 已撤回 {ok} 条内容相同的消息。")
        if not ok:
            lines.append("❌ 这几条内容相同的消息，一条都没撤成。")
        if expired:
            lines.append(f"⏱ 另有 {expired} 条超出平台撤回时限，没能撤回。")
        if failed:
            lines.append(f"❌ 另有 {failed} 条撤回失败：{detail}")
            if hint:
                lines.append(hint)
        if noid:
            lines.append(
                f"⚠️ 另有 {noid} 条记录里没有「消息 ID」，**没有发请求** —— "
                "去「操作台 → 原始记录」页按时间找到它们手动撤。"
            )
        if saturated:
            #: 检索上限是**性能参数**、不是判据：不许声称"就这些"。
            lines.append("⚠️ 候选已达检索上限，可能还有更早的同内容消息没被列出。")
        return "\n".join(lines)


__all__ = ["RecallQuotedCommand"]
