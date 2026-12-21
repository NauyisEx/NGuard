"""被**分发门**拦下的消息，也要落进原始留痕（``raw_messages``）。

与 :mod:`core.history_sink` 是同一件事的两半，理由完全相同，先读那一篇。

为什么还需要这一支（2026-10-09，用户报「撤销说找不到这条消息」）
----------------------------------------------------------------
``history_sink`` 修的是**上下文历史**（判后面那条时模型要看到前面）。
但**撤回**用的是另一份记录：``raw_messages``（``store.find_quoted_message``
按「引用里的 ``REFIDX_…``」去反查那一行的 ``message_id``）。

而 ``raw_messages`` 的落盘当时仍写在**阶段层**（``RawArchiveStage``，
``after="collect"``）—— 于是被**分发门**在阶段之前 ``IGNORE`` 掉的消息
**一次都没被存过**：

* ``CacheGate``（``dedup_hit``）—— 复读去重 / 同图（图片哈希）命中；
* ``ExemptionGate``（``exempt_group_admin`` / ``exempt_user``）—— 群主/管理员的发言、免审名单。

⇒ 用户在群里**看得见**那条消息（机器人也确实收到了，日志里甚至有它的审核记录），
但**引用它发「群守卫撤回」，本地一定查不到** —— 回执是
"引用的这条消息我**没有记录**"。用户只能判成"这功能有 bug"。

**"跳过判定"不等于"这条消息不存在"。** 去重省的只是**送审**，
豁免省的只是**判定** —— 两者都不该省掉**记录**。
（这与 ``history_sink`` 的结论是同一句话，只是当时只改了历史那一半。）

为什么单独一个模块
------------------
``core/pipeline.py`` 是主干、贴着行数预算；这里只有"该不该补 + 取服务 + 兜异常"。
与 ``history_sink`` 一样，刻意让"补落盘点"有一个**唯一的、可被测试直接指着的地方**。

边界（**不许扩张**）
--------------------
只有下面这些"跳过"才补落盘。**"这个群/这个机器人实例不归我管"一律不落**——
那类跳过（``platform_not_enabled`` / ``group_not_configured``）若也照存，
等于把**用户没配置过的群**的聊天记录悄悄存下来，那是越权，不是留痕。

两支落盘点，**同一张清单**
--------------------------
本模块现在服务**两种**入口，但"该不该落"这件事**只有一处决定**（就是本文件的清单）：

1. **分发层**（``DispatchDecision.reason``）—— 由 ``core/pipeline.py`` 在
   "计划不是 REVIEW" 那一支调用（``dispatch_reason`` 就是那张清单里的码）；
2. **阶段层短路**（``StageResult.stop``）—— 由 ``core/pipeline.py`` 的**短路分支**
   统一补落盘，用的码由 :data:`SHORT_CIRCUIT_ARCHIVE` 给出。

⚠️ 为什么阶段层也要走这张清单（2026-10-17 用户报「图片发第二遍后撤回说找不到」）
-------------------------------------------------------------------------------
图片复读（``ImageRepeatStage``）在**阶段链里短路**，而它当时的落点
**早于** ``RawArchiveStage``（``image_dedup`` 在 ``raw_archive`` 之前）——
于是被短路的那些图**一行都没进 ``raw_messages``**：群里看得见、机器人也确实收到了，
但面板「原始记录」里没有、撤回也就无从发起。**"跳过送审"从来不等于"这条消息不存在"。**

⚠️ 刻意**不做**"给 ``short_circuit:`` 整体加前缀豁免"：那等于让**将来新增的短路点
自动获得"要落盘"这个决定**，把本文件开头那条纪律（"新门必须显式决定它落不落"）拆掉。
现在走 :data:`SHORT_CIRCUIT_ARCHIVE` **逐点登记**：没登记 => fail-closed 不落盘，
但会被 ``e2e_recall_archive_on_skip.py`` 的门禁判红，逼人显式表态。
"""

from __future__ import annotations

from typing import Any, Mapping

from .log import get_logger

_log = get_logger()

#: 精确匹配的"跳过原因" —— 这些门的语义是"不看内容/不做判定"，
#: 但消息**确实到达了本机器人**，因此必须留下可撤回的记录。
_ARCHIVE_EXACT: frozenset[str] = frozenset(
    {
        # 豁免门：群主 / 群管理员
        "exempt_group_admin",
        # 豁免门：免审名单
        "exempt_user",
        # 命令门：命令消息本身（用户可能引用另一条命令消息）
        "command",
        # 未配置门的**命令兜底**（命令门漏判时它把命令送进命令通道）——
        # 它同样是 `DispatchPlan.COMMAND`，也就是"一条命令消息"，一样要能撤回。
        "command_fallback",
        # 无权限命令（`core/dispatch.CommandGate`，撤回开关开着时的去向）：普通成员发了
        # 一条他**没有权限**的命令。**与 `command` / `command_fallback` 同一支理由** ——
        # 越权命令跳过的是**执行**，不是"这条消息的存在"：它同样在群里、同样可能被引用，
        # 一样要能撤回。且**不新增任何隐私暴露面**：这是同一个**已配置**的群，
        # 本来就已经在这张表留痕（只有"不归我管"的群才不许代存，见 NEVER_ARCHIVE）。
        "unauthorized_command",
        # 同上：**看着像命令、但没命中任何已注册命令**的那一支（同一张脸，同一种跳过）。
        "unauthorized_command_unmatched",
        # 缓存门：复读去重 / 同图命中。真实值是 `dedup_hit:<指纹>`，
        # 但指纹理论上可能是空串 ⇒ 不带尾巴的形态也一并认下（同一种跳过）。
        "dedup_hit",
        # ★ **图片复读命中**（阶段层短路，`ImageRepeatStage`）。见 SHORT_CIRCUIT_ARCHIVE。
        # 与 `dedup_hit` 是**同一件事的两种口径**，但**刻意不复用它的前缀**：
        #   · 它们由**不同的层**产生（分发门 vs 阶段短路），事后统计要分得开
        #     "文本复读省下的"与"图片复读省下的"；
        #   · 复用前缀等于让一处新跳过去**继承**为另一套机制做的决定 ——
        #     本项目要的是"每个跳过点自己显式表态"。
        # 它跳过的是**送审**（省一次视觉模型调用），**不是记录**。
        "image_dedup_hit",
        # 这个群**已配置**、但配置里把审核关掉了。
        # 为什么仍然落盘：**关掉的是"审核"，不是"记录"** ——
        # 记录由全局开关 `raw_archive_enable` 管（本项目不做按群配置）。
        # 这也与既有做法一致：上下文历史（`core/history_sink.py`）本来就把
        # 这类消息记下来了。若不落盘，「群守卫撤回」在这个群里会**永远**报
        # "查不到记录"（命令通道是通的、功能却必然失败 —— 正是今天这个形态）。
        "group_review_disabled",
        # 每日定时审核时段之外：不做判定，但本群消息仍留痕。
        "group_review_schedule_inactive",
    }
)

#: 前缀匹配的"跳过原因"（原因码后面还跟着指纹）。
_ARCHIVE_PREFIXES: tuple[str, ...] = (
    # 缓存门：复读去重 / 同图命中（`dedup_hit:<指纹>`）
    "dedup_hit:",
)

#: **明确不落盘**的那些原因码 —— 与上面两项合起来构成"分类清单"。
#:
#: 为什么要把"不落"也写出来（而不是靠"没列进去就不落"）：那正是今天这个 bug 的
#: 形态 —— 一道门**静默地**不落盘，谁也不知道。写出来以后，
#: ``e2e_recall_archive_on_skip.py`` 会把源码里出现的每个分发原因码都拿来对照，
#: 出现**没归类**的代码就变红 ⇒ 将来新增一道门时**必须**显式决定它落不落。
NEVER_ARCHIVE: frozenset[str] = frozenset(
    {
        # 插件总开关关了 —— 什么都不该记
        "plugin_disabled",
        # 不是本插件支持的平台
        "platform_unsupported",
        # 一个生效的机器人实例都没有
        "platform_scope_empty",
        # 这条消息属于**没启用**的机器人实例
        "platform_not_enabled",
        # 这个群没建过配置 ⇒ 不归我管（隐私边界：不许代存用户没配置的群）
        "group_not_configured",
        # 库里**有**配置、但那份配置的群标识与本群对不上（把群标识写错了）⇒
        # 对本群而言等于"没配置"，同样不归我管。
        "ref_mismatch",
        # 平台**重复推送**同一条（官方明确可能重复）：第一条已落盘，再存就是重复行
        "duplicate_event",
    }
)


#: **阶段级短路**（``StageResult.stop``）的显式决策表：**阶段名 → 落盘用的原因码**。
#:
#: 为什么单列一张表而不是复用分发层那张：两者的**入口不同、守卫也不同**——
#: 分发层的码由 ``DispatchDecision.reason`` 带出，本表的码由
#: ``GuardPipeline._run_stages`` 从 ``short_circuit``（阶段名）翻译而来。
#: 但"该不该落"这件事仍然只有一处决定（就是本文件）。
#:
#: ⚠️ **只登记"这条消息确实到了本机器人、只是没送审"的短路点**。
#: 未登记的阶段短路 => :func:`short_circuit_reason` 返回空串 => fail-closed 不落盘，
#: 且会被 ``e2e_recall_archive_on_skip.py`` 的门禁判红（逼人显式决定）。
#: **绝不做前缀豁免**（那会让新短路点自动获得"要落盘"的决定，拆掉显式决策这条纪律）。
SHORT_CIRCUIT_ARCHIVE: Mapping[str, str] = {
    # 图片复读（表情包刷屏）：同一张图第二次起直接短路，不重复归一化、不重复送审。
    # 为什么必须落：跳过的是**送审**，不是**记录** —— 不落盘的话，引用它发
    # 「群守卫撤回」一定回"查不到记录"（用户 2026-10-17 报的就是这一条）。
    "image_dedup": "image_dedup_hit",
}

#: **明确不落盘**的阶段短路点（阶段名）。与 :data:`SHORT_CIRCUIT_ARCHIVE` 合起来
#: 构成"短路点分类清单" —— 将来新增一个短路点，必须落进二者之一，否则门禁判红。
#:
#: 目前为空：全插件唯一的阶段短路点就是 ``image_dedup``（见上）。
#: 空集合**不等于**"没有分类清单"，它是"已分类的结论是：没有已知的'不落盘'短路点"。
NEVER_ARCHIVE_SHORT_CIRCUIT: frozenset[str] = frozenset()


#: 诊断串里的**纯记账**跳过码前缀（``*:skipped:*`` / ``*_skipped`` 这一族）。
#:
#: ⚠️ 这些**不是**"跳过审核"的路线：消息已经进了审核链并已落盘，它们只是
#: **阶段 / 动作层面**"这一步没做，或测试模式下被跳过"的如实记账
#: （``simulate`` / ``selftest`` 的记账占绝大多数）。
#: 因此它们**既不进** :data:`_ARCHIVE_EXACT`（没有"漏记一条消息"这件事要补），
#: **也不进** :data:`NEVER_ARCHIVE`（那不是"不落盘的决定"，两回事）。
#:
#: 单列出来，是为了让门禁把三张清单**一起**要求"显式登记"：出现一个新的跳过码时，
#: 必须有人明确回答"它属于哪一类"，而不是悄悄沿用默认。
NON_ARCHIVE_NOTE_PREFIXES: tuple[str, ...] = (
    "gate:platform_scope:skipped:",
    "gate:event_dedup:skipped:",
    "command:skipped:",
    "unauthorized_recall:skipped:",
    "raw_archive:skipped:",
    "record:skipped:",
    # 断网补判（动态关 / 自检 / 模拟）——
    # 消息已进审核链、也已落盘，这只是「补判入队」这一步没做。
    "backfill:skipped:",
    "act:skipped:",
    "preempt:skipped:",
    "preempt:action_skipped:",
    "judge:llm_skipped:",
    # 判定留痕（2026-10-18）：测试模式 / 开关关掉时这一步没做。
    # 消息已进审核链、也已落盘，只是"没写 judge_calls 那一行"。
    "judge_trace:skipped:",
    "image:skipped:",
    "recall_context:rescan_skipped:",
    "collect:card_skipped",
)


def classify(reason: Any) -> str:
    """把原因码归成 ``"archive"`` / ``"never"`` / ``"unknown"``。

    ``"unknown"`` 是**故意存在的一档**：它让"新加了一道门但忘了归类"
    变成**可见的**（测试会红），而不是悄悄沿用"不落盘"这个默认。
    """
    text = str(reason or "").strip()
    if not text:
        return "unknown"
    if text in _ARCHIVE_EXACT or text.startswith(_ARCHIVE_PREFIXES):
        return "archive"
    base = text.split(":", 1)[0]
    if text in NEVER_ARCHIVE or base in NEVER_ARCHIVE:
        return "never"
    return "unknown"


def should_archive(reason: Any) -> bool:
    """这个"跳过原因"是否**仍然要留痕**。

    方向是 **fail-closed**：认不出来的原因码一律**不落盘**（隐私边界优先）。
    但"认不出来"不该长期存在 —— :func:`classify` 就是为了让它可见。
    """
    return classify(reason) == "archive"


def short_circuit_decided(stage_name: Any) -> bool:
    """这个阶段短路点是否**已被显式决策**（登记要落盘 / 显式登记为不落盘）。

    门禁（``e2e_recall_archive_on_skip.py``）据此把"出现了一个没人管过的短路点"判红。
    """
    name = str(stage_name or "").strip()
    if not name:
        return False
    return name in SHORT_CIRCUIT_ARCHIVE or name in NEVER_ARCHIVE_SHORT_CIRCUIT


def skip_code_of(reason: Any) -> str:
    """把"跳过去向码"折成**稳定可展示**的码（去掉指纹之类的尾巴）。

    为什么需要它（2026-10-19 用户实测）：面板要给"为什么没判"一个**确定**的解释，
    而分发层给出的码常带指纹 —— ``dedup_hit:9jzmQOhZ``。同一个原因带不同的尾巴，
    界面就只能靠前缀去猜，而"猜"正是这一版要根除的东西。
    这里把尾巴按**已登记的清单**裁掉：``dedup_hit:9jzmQOhZ`` ⇒ ``dedup_hit``。

    ⚠️ 只裁**清单里认得的**。不认得的码原样返回 —— 宁可界面上显示一串原始码，
    也不许因为"看不懂就砍掉"而给出一个错的解释。
    """
    text = str(reason or "").strip()
    if not text:
        return ""
    head = text.split(":", 1)[0]
    if head in _ARCHIVE_EXACT or head in NEVER_ARCHIVE:
        return head
    return text


def short_circuit_reason(stage_name: Any) -> str:
    """阶段短路 → **补落盘用的原因码**；不该落时返回空串（fail-closed）。

    两道门都要过，缺一不可：

    * 该阶段在 :data:`SHORT_CIRCUIT_ARCHIVE` / :data:`NEVER_ARCHIVE_SHORT_CIRCUIT`
      里被**显式决策**过（否则返回空串 ⇒ 调用方不补落盘）；
    * 换出来的原因码本身在 :data:`_ARCHIVE_EXACT` 里（:func:`should_archive` 为真）。

    ⚠️ 第二条不能省：只登记了映射、忘了把码加进 ``_ARCHIVE_EXACT`` 时，
    ``remember_raw_message`` 内部会**静默无事发生** —— 那是"以为修好了、其实没落盘"，
    本项目最忌讳的形态。这里直接返回空串，并且门禁会单独盯着这种"半登记"。
    """
    name = str(stage_name or "").strip()
    if not short_circuit_decided(name):
        return ""
    code = str(SHORT_CIRCUIT_ARCHIVE.get(name, "") or "")
    return code if should_archive(code) else ""


def note_prefix_registered(prefix: Any) -> bool:
    """这个诊断串跳过码前缀是否已被显式登记为"纯记账"（见 :data:`NON_ARCHIVE_NOTE_PREFIXES`）。"""
    text = str(prefix or "").strip()
    if not text:
        return False
    return any(text == item or text.startswith(item) for item in NON_ARCHIVE_NOTE_PREFIXES)


async def remember_raw_message(
    services: Mapping[str, Any] | None,
    envelope: Any,
    settings: Any = None,
    *,
    policy: Any = None,
    raw_payload: Any = None,
    reason: Any = "",
    skip_reason: Any = "",
) -> bool:
    """把这个"被跳过"的消息补进原始留痕。返回 ``False`` **只说补落盘失败**。

    三种情况（与 :func:`core.history_sink.remember_message` 同语义）：

    * 这个跳过原因**不该留痕** / 没有 ``raw_archiver`` 服务 → ``True``：
      无事可做，不是失败 —— 返回 False 会让调用方误计一次跳过；
    * 落盘成功 → ``True``；
    * 落盘抛异常 → ``False``（调用方**必须**留痕：静默吞掉会让
      "撤回又查不到了"变成查不出来的问题）。

    **落盘失败绝不影响审核**：本函数只负责写记录，不参与任何判定。
    """
    if not should_archive(reason):
        return True
    archiver = (
        services.get("raw_archiver") if isinstance(services, Mapping) else None
    )
    if archiver is None:
        return True
    try:
        #: ``skip_reason`` 只有短路补落盘才非空；正常路径传空串（不写这个键）。
        result = await archiver(
            envelope, settings, policy, raw_payload, skip_reason=skip_reason
        )
    except Exception as exc:
        _log.warning("[N-Guard] 被跳过的消息补落盘失败：%s", type(exc).__name__)
        return False
    # ⚠️ 落盘实现**刻意不抛异常**（写不进去只如实返回 ``reason``）——
    # 所以这里必须**看返回值**。只看异常的话，"没存进去"会静默消失，
    # 而它正是本模块存在的理由（下一次又是"引用它却说没有记录"）。
    # 三种非失败：``""``（成功时不会有）、``no_store``（没有存储可写）、
    # ``disabled``（用户本来就关掉了留痕）。
    if isinstance(result, Mapping) and not result.get("stored"):
        why = str(result.get("reason") or "")
        if why not in ("", "no_store", "disabled"):
            _log.warning("[N-Guard] 被跳过的消息补落盘未成功：%s", why)
            return False
    return True


__all__ = [
    "NEVER_ARCHIVE",
    "NEVER_ARCHIVE_SHORT_CIRCUIT",
    "NON_ARCHIVE_NOTE_PREFIXES",
    "SHORT_CIRCUIT_ARCHIVE",
    "classify",
    "note_prefix_registered",
    "remember_raw_message",
    "short_circuit_decided",
    "short_circuit_reason",
    "should_archive",
    "skip_code_of",
]
