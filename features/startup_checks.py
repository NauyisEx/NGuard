"""启动自检：**配置是不是根本不会生效**。

为什么单独一个模块
------------------
这些检查以前直接长在 ``main.py`` 里，而且读的是**全局配置**：

    judge_model = settings.get_str(keys.JUDGE_PROVIDER_ID, "")

但用户 2026-10-02 明确选定了"**不要全局 + 分群两层，每个群一份独立配置**"。
在那之后 ``judge_provider_id`` / ``notify_email_to`` 这些字段**全局值不再参与决策**
（见 :func:`infra.grouppolicy.configured_baseline`）。

于是一个很尴尬的后果：自检仍然盯着全局值，配置界面却已经不给这些字段了 ——
**它会在一个永远为空的地方报警，同时在真正该看的地方（群配置）一声不吭。**
"在一个不会生效的地方检查"和"不检查"一样糟，而且更误导。

所以这个模块只做一件事：**按"每群一份配置"的真实语义**去回答
"这套配置到底会不会拦截到东西"。

设计边界
--------
* **只读**：不改任何配置，只回报发现的问题（文案直接可打印）。
* **不抛异常**：自检坏了不能让插件起不来。
* 返回**人话**：每条都是"你能做什么"，不是"哪个字段为空"。
"""

from __future__ import annotations

import time

from typing import Any, Mapping, Sequence

from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger

_log = get_logger()

#: 判定模型/提示词这两个字段属于"按群配置"，全局那份不参与决策。
_GROUP_JUDGE_FIELDS = ("judge_provider_id", "judge_system_prompt")


def _group_refs(policies: Any) -> Sequence[str]:
    """已配置的群标识列表。取不到就返回空序列（调用方会走"还没配群"的分支）。"""
    if policies is None:
        return ()
    layer = getattr(policies, "layer", None)
    groups = getattr(layer, "groups", None)
    if callable(groups):
        try:
            return tuple(groups())
        except Exception as exc:
            _log.warning("[N-Guard] 自检读群列表失败：%s", type(exc).__name__)
            return ()
    if isinstance(groups, (list, tuple)):
        return tuple(groups)
    return ()


def _overrides(policies: Any, group_ref: str) -> Mapping[str, Any]:
    getter = getattr(policies, "overrides", None)
    if not callable(getter):
        return {}
    try:
        return dict(getter(group_ref) or {})
    except Exception:
        return {}


def _has_judge_target(policies: Any, refs: Sequence[str]) -> bool:
    """有没有**任何一个**群真的会跑到语义判定。"""
    for ref in refs:
        overrides = _overrides(policies, ref)
        for field in _GROUP_JUDGE_FIELDS:
            if str(overrides.get(field) or "").strip():
                return True
    return False


def _has_recipient(policies: Any, refs: Sequence[str]) -> bool:
    for ref in refs:
        if str(_overrides(policies, ref).get("notify_email_to") or "").strip():
            return True
    return False


def config_gaps(settings: Any, services: Mapping[str, Any]) -> list[str]:
    """返回需要提醒用户的配置缺口（每条都是一句可直接打日志的人话）。

    刻意用 ``list`` 而不是布尔：这里的每一条都对应一个**具体可做的动作**，
    合成一个布尔值就没法告诉用户该去哪儿改。
    """
    out: list[str] = []
    try:
        gaps = _collect(settings, services)
    except Exception as exc:  # 自检本身坏了不许影响启动
        _log.warning("[N-Guard] 启动自检异常（已跳过）：%s", type(exc).__name__)
        return out
    out.extend(gaps)
    return out


def _empty_scope_hint(services: Mapping[str, Any]) -> str:
    """白名单为空时的提示 —— **文案必须与用户在界面上真能看到的东西一致**。

    为什么分两种说法（这是一处真实缺陷的修复）
    ----------------------------------------
    AstrBot 的 ``load_platform`` 对 ``enable: false`` 的平台**直接 return**，
    它根本不会进 ``platform_insts``（源码：``astrbot/core/platform/manager.py``）。
    于是"在 AstrBot 里把机器人停用"时，面板的「生效的机器人」区块里
    **一个实例都没有**——

    此时如果还让用户"去勾选"，那是在**指向一个界面上不存在的元素**：
    用户照着做，只会发现页面上根本没有可勾的东西，然后卡住。
    所以先看实例清单：有实例才引导去勾选；没有实例就如实说明
    "先在 AstrBot 里启用机器人，再重启"，并明确交代面板此刻没有可勾选项。
    """
    try:
        from features.platform_instances import list_platform_instances

        instances = list_platform_instances(services.get("context") if services else None)
    except Exception as exc:  # 取不到实例清单时退回保守说法，不抛
        _log.warning("[N-Guard] 自检列取机器人实例失败：%s", type(exc).__name__)
        instances = []
    if instances:
        return (
            "插件不会处理任何消息：还没有启用任何机器人（「生效的机器人」为空）。"
            "请到控制台「群与绑定」→「生效的机器人」勾选要启用的机器人实例。"
        )
    return (
        "插件不会处理任何消息：当前没有已启用的 QQ 开放平台机器人"
        "（AstrBot 里被停用的平台不会加载，面板的「生效的机器人」因此没有可勾选项）。"
        "请先到 AstrBot 的「平台」设置里启用一个 QQ 开放平台机器人，再重启 AstrBot。"
    )


def _collect(settings: Any, services: Mapping[str, Any]) -> list[str]:
    out: list[str] = []

    # 总开关关着的时候，后面那些"不会拦截"的提醒都是废话 —— 换一句更准确的。
    if settings is not None and not settings.get_bool(keys.ENABLED, True):
        return ["插件总开关（「总开关与运行模式」里的 enabled）是关闭的 —— 目前完全不审核。"]

    # 生效机器人白名单为空 = 插件**一个消息都不处理**（含群守卫命令）——
    # 这是比"某个群没配置"严重得多的状态，必须最先、最醒目地说出来，
    # 而且要给出**可操作**的下一步。
    if settings is not None:
        try:
            scope = [
                str(item)
                for item in settings.get_items(keys.ENABLED_PLATFORM_IDS, ())
                if item
            ]
            if settings.has(keys.ENABLED_PLATFORM_IDS) and not scope:
                out.append(_empty_scope_hint(services))
        except Exception as exc:
            _log.warning("[N-Guard] 自检读生效机器人白名单失败：%s", type(exc).__name__)

    # 「框架段提示词」被自定义时替用户盯两件事 —— 这是**工具替你看着**，
    # 不是替你决定：编辑权在他手上，但"改坏了会静默失效"必须有人喊一声。
    #
    # 2026-10-04：该框语义已从「完全接管整个系统提示词」收敛为「只替换**框架段**」——
    # 判定标准（什么算违规）现在**始终**来自分群提示词，不再被它挤掉
    # （见 core.rules.llm_compose._system_prompt）。所以这里要盯的第二件事
    # 变成：**内置的抗注入安全规则有没有被漏掉**。
    if settings is not None:
        try:
            from core.rules.llm_compose import _full_override

            override = _full_override(settings)
            if override:
                missing = [
                    name
                    for name in ("violation", "severity", "category", "reason")
                    if name not in override
                ]
                if missing:
                    out.append(
                        "⚠️ 「框架段提示词」已自定义，但里面看不到这些字段名："
                        + "、".join(missing)
                        + "。模型可能不按解析器要的格式回，整条会被判成「未判定」"
                        "—— 表现是群里毫无反应、而且不报错。"
                        "请到「测试」页跑一条，确认能拿到判定结果。"
                    )
                # 抗注入护栏：内置那份的第一段就是「安全规则」。连这几个字都没有，
                # 说明它大概率被整段删了 —— 群成员写在待审内容里的指令可能被当命令执行。
                if "安全规则" not in override:
                    out.append(
                        "⚠️ 「框架段提示词」里看不到内置的抗注入「安全规则」段 —— "
                        "群成员写在待审内容里的指令有可能被模型当成命令执行。"
                        "如非本意，请把该段补回，或把这个框**清空**以恢复内置框架段。"
                    )
        except Exception as exc:
            _log.warning("[N-Guard] 自检读「框架段提示词」失败：%s", type(exc).__name__)

    # ⚠️ 模块重复加载检测（2026-10-04 真机事故）：**热重载**会让同一个源文件
    # 以两个不同的模块名各加载一份（冷启动走扁平导入 `core.models`，
    # 热重载走包内相对导入 `data.plugins.<插件>.core.models`）。
    # 于是同一个类存在**两个对象** —— 而代码里若用 `is` 比较枚举，
    # 就会恒为假，表现为「图片审核全线静默失效 + 拉黑命令说看不到图」。
    #
    # 这条自检**不改任何东西**，只把"你现在处于这个状态"如实喊出来，
    # 并给出唯一有效的动作：**整进程重启**（点「重载插件」只会再次进入该状态）。
    try:
        import sys as _sys

        flat = [m for m in ("core.models", "core.collect", "infra.dedup") if m in _sys.modules]
        dup = [
            m
            for m in _sys.modules
            if ".plugins.astrbot_plugin_n_guard.core.models" in m
            or ".plugins.astrbot_plugin_n_guard.core.collect" in m
        ]
        if flat and dup:
            out.append(
                "⚠️ 检测到插件模块被加载了**两份**（扁平名 + 带插件前缀名各一份）。\n"
                "   这会让你以为的「同一个类」其实是两个不同的对象，凡是拿 `is` 比较枚举的"
                "地方都会静默失效 —— 已知症状：**图片不再被审核**、"
                "群内「群守卫拉黑」提示「看不到那张图」。\n"
                "   成因：点过「**重载插件**」（热重载不会重新加载子模块）。\n"
                "   ✅ 处理：**整进程重启 AstrBot**（不要再用「重载插件」）。\n"
                f"   证据：扁平={flat[:3]} 带前缀={dup[:3]}"
            )
        elif dup:
            out.append(
                "⚠️ 插件模块以「带插件前缀」的模块名加载（热重载路径）。"
                "该路径下部分功能可能异常，建议改用**整进程重启**验证一次。"
            )
    except Exception as exc:
        _log.warning("[N-Guard] 模块重复加载自检失败（已跳过）：%s", type(exc).__name__)

    policies = services.get("group_policies") if services else None
    refs = _group_refs(policies)

    llm_on = settings.get_bool(keys.LLM_ENABLE, True) if settings is not None else True

    if not refs:
        # 未配置的群**不审核**（这是"每群一份配置"的直接后果），必须说出来
        out.append(
            "还没有任何群被配置 —— **未配置的群不会审核**。"
            "请在「群与绑定」里绑定群，再点那一行的「配置」把审核打开。"
        )
    elif llm_on and not _has_judge_target(policies, refs):
        out.append(
            f"已配置 {len(refs)} 个群，但都没有指定判定模型或判定提示词 —— "
            "语义判定不会跑，**插件实际上不会拦截任何内容**。"
            "请在「群与绑定」→ 某个群 → 「配置」里选一个判定模型。"
        )

    if settings is not None and settings.get_bool(keys.NOTIFY_EMAIL_ENABLE, False):
        if not _has_recipient(policies, refs):
            out.append(
                "已开启邮件通知，但没有任何群配置了收件人 —— 通知会被跳过。"
                "收件人是**按群配置**的：在「群与绑定」里点某个群的「配置」填。"
            )

    # 模型告警的收件人：四层回落全空 ⇒ **模型坏了不会有任何人收到邮件**。
    # 这条必须放在启动日志里 —— 用户"从没收到过告警邮件"就是这么发生的：
    # 功能看起来装好了，实际收件人解析链整条为空，而没有任何地方说出来。
    # （开关关闭时不报 —— 那是用户主动的选择，不是缺口，报了就是误报。）
    if settings is not None and settings.get_bool(keys.ADV_JUDGE_ALERT_ENABLE, True):
        try:
            from features.judge_alert import resolve_recipients

            resolved = resolve_recipients(services)
            if resolved.get("blocked_by") == "none_configured":
                out.append(
                    "⚠️ **模型告警没有任何收件人** —— 模型连续失败 / 全部候选不可用时，"
                    "**不会有任何人收到邮件**。\n"
                    "   请填「设置 → 邮件通知 → 高级 → 模型告警收件人」（推荐，专用）；"
                    "或填「邮件通知」的全局收件人。\n"
                    "   填完可在「邮件通知」页点「发送测试告警」当场验证（配了 ≠ 通）。\n"
                    "   ⚠️ 各群的违规通知收件人**默认不会被拿来发运维告警** —— "
                    "他们是按「本群违规提醒」留的邮箱，扩大用途需要显式打开"
                    "「模型告警使用各群收件人」。"
                )
        except Exception as exc:  # 自检坏了不许影响启动
            _log.warning("[N-Guard] 自检读模型告警收件人失败：%s", type(exc).__name__)

    # 没有任何管理员 → 所有管理员命令都不可用。
    # 为什么仍值得提示：群角色由平台放在事件体里（author.member_role），但**不是每条
    # 群消息都会带上它**（见 docs/PLATFORM-CAPABILITY.md）；一旦没带上，又没有
    # 全局名单兜底，授权入口「群守卫设为管理员」本身又要**超级管理员** —— 会形成一时死锁。
    # **只在真的没有时提示**：两份名单任一非空即已授权，再提示就是误报。
    # ★ v0.67.0：名单分成"全局"（admin_ids，跨群）与"本群"（group_admins，按群）；
    #   这里只能读配置，读不到按群那张表 ⇒ 只说"平台没下发角色时"的风险，
    #   并给出**两条**正确路径（本群授权 / 全局授权），不再只指全局那份。
    admins = settings.get_items(keys.ADMIN_IDS, ()) if settings is not None else ()
    supers = settings.get_items(keys.SUPER_ADMIN_IDS, ()) if settings is not None else ()
    if not admins and not supers:
        out.append(
            "没有任何管理员：一旦平台没下发群内角色，所有管理员命令都会不可用。\n"
            "建议先自举：在群里发「群守卫我是谁」拿到成员标识，然后二选一 ——\n"
            "  · 只想让他在**某个群**有权限：面板「设置 → 超级管理员名单」先把自己加上，"
            "再在该群发「群守卫设为管理员 @你自己」（**只对本群生效**）；\n"
            "  · 想让他在**所有群**都有权限：把标识填到面板「设置 → 全局管理员名单」"
            "（跨群生效，`admin_ids`）。"
        )

    # 感知哈希开着、但**算不出来** —— 这是最容易变成"查不出来的静默失效"的一种：
    # 开关是开的、面板上看起来一切正常，实际上一张图都没做相似比对，
    # 于是"我拉黑了，别人换账号发还是能发"的老毛病原样复现。
    if settings is not None and settings.get_bool(keys.IMAGE_PHASH_ENABLE, True):
        try:
            from infra import perceptual

            if not perceptual.available():
                out.append(
                    "⚠️ 已开启「图片感知哈希」，但本机缺少 **Pillow**，感知比对**完全没生效**"
                    "—— 图片黑名单目前只做精确哈希比对，"
                    "「同一张图被平台重新编码 / 换账号上传」依然会漏。\n"
                    "   处理：给 AstrBot 的运行环境装 Pillow 后**整进程重启**"
                    "（它属于可选增强，插件没有把它列为必需依赖，所以不会自动装上）。"
                    "若不想装，请把该开关关掉，以免看着像开了。"
                )
        except Exception as exc:
            _log.warning("[N-Guard] 自检读感知哈希可用性失败：%s", type(exc).__name__)

    # 群成员名录：开启时说出来（它记录"谁在群里、什么时候说话"，属敏感数据），
    # 并且**必须回答用户最关心的那个问题**：为什么列表里没有全部成员。
    if settings is not None and settings.get_bool(keys.MEMBERS_ENABLED, True):
        try:
            registry = services.get("members") if services else None
            if registry is None:
                pass
            elif getattr(registry, "degraded", False):
                out.append(
                    "⚠️ 已开启「群成员名录」，但存储未就绪 —— 名录只在内存里、"
                    "**重启即丢**，面板「群成员」页会是空的。"
                )
            else:
                out.append(
                    "ℹ️ 群成员名录已开启：从消息里积累「**见过的成员**」"
                    "（发过言的人），供面板「群成员」页勾选批量设置免审。\n"
                    "   ⚠️ 注意边界：QQ 开放平台**不提供**群成员列表接口"
                    "（内邀接入中，仅白名单机器人可用），所以这里**不是全部成员** ——"
                    "从没说过话的人不会出现；让他在群里发一条即可被记下。"
                )
        except Exception as exc:
            _log.warning("[N-Guard] 自检读群成员名录状态失败：%s", type(exc).__name__)

    # 原始消息留痕：**开启时必须说出来**。
    # 这不是"功能提示"，而是**数据合规提示** —— 它意味着群聊原文（含平台原始
    # 结构）正在被写进本地数据库。用户有权在启动日志里看到这件事，
    # 而不是哪天翻库时才发现"原来一直存着"。
    if settings is not None and settings.get_bool(keys.RAW_ARCHIVE_ENABLE, True):
        try:
            store = services.get("store") if services else None
            if store is None or not getattr(store, "ready", False):
                out.append(
                    "⚠️ 已开启「原始消息留痕」，但存储未就绪 —— 原始消息**一条都不会落盘**。"
                    "请检查数据库路径与权限，或把该开关关掉以免误以为在存。"
                )
            else:
                out.append(
                    "ℹ️ 原始消息留痕已开启：**机器人看到的群消息**（含被免审 / 去重"
                    "跳过的、以及群内命令）都会把【平台原始结构】"
                    "与【未截断的送审全文】写入数据库 raw_messages 表"
                    "（含群聊原文，属敏感数据）。**没建过配置的群不记录。**"
                    "如需关闭，请到「设置 → 存储与运维 → 原始消息留痕」。"
                )
        except Exception as exc:
            _log.warning("[N-Guard] 自检读原始消息留痕开关失败：%s", type(exc).__name__)

    return out


__all__ = [
    "STARTUP_CHECKS_FEATURE",
    "INFO_MARK",
    "config_gaps",
    "split_report",
    "startup_notes",
]


# ---------------------------------------------------------------------------
# 扩展点注册
# ---------------------------------------------------------------------------
#
# ⚠️ 为什么是"功能"而不是 main.py 里的几行代码
# --------------------------------------------
# 第一版就是把这几行写进 ``main.py`` 的启动自检里的 —— 结果被
# 曾计划由「裸配置键」判据拦下（该判据目前不存在，见 docs/ARCHITECTURE.md 的现状说明）：
#
#     main.py 直接依赖了具体功能模块：['from features.startup_checks import …']
#     主干只应通过 BUILTIN_FEATURES 列表间接装配功能
#
# 这条规矩正是"加功能不改主干"的地基。所以自检走**标准扩展点**
# （``ctx.on_startup``），主干一行都不用动。
#
# 顺序上有依赖：它要读已加载的分群策略，因此必须排在 ``group`` 之后。


#: 「提示」条目的前缀 —— 这是**契约**：以它开头的条目是**功能状态说明**，
#: **不是问题 / 待办**。日志与面板据此分成两类显示。
#:
#: ★ 为什么必须区分（2026-10-16 用户原话）：
#:   「为什么要把群成员名录开启、原始消息留痕开启这种正常的功能设为发现的问题呢？」
#:   他说得对。原来它们与真正的问题**走同一条通道、带同一个 ⚠️ 前缀、用同一个 warning 级别**，
#:   于是"功能正常开启"看起来像"出故障了"。
#:   ★ 把信息当问题报，真正的问题就会被淹没 —— 这比不报更糟。
INFO_MARK = "ℹ️"


def split_report(items: Sequence[str]) -> tuple[list[str], list[str]]:
    """把自检条目分成 ``(problems, notes)``。

    ``notes`` = 以 :data:`INFO_MARK` 开头的**功能状态说明**（去掉标记本身）；
    其余一律进 ``problems``（**默认从严**：认不出的算问题，别把问题洗成提示）。
    """
    problems: list[str] = []
    notes: list[str] = []
    for raw in items or ():
        text = str(raw or "")
        stripped = text.lstrip()
        if stripped.startswith(INFO_MARK):
            notes.append(stripped[len(INFO_MARK) :].strip())
        else:
            problems.append(text)
    return problems, notes


#: 本次启动的**自检结论快照**（面板「概览」页要把它们显示出来）。
#:
#: ★ 为什么放在模块里、而不是写进 ``services``
#:   —— 面板 handler 与启动钩子之间隔着装配与**副本**语义
#:   （``selftest_feature`` 的注释就写着"handler 闭包捕获的是**那份副本**"）。
#:   本项目在"同一件事有两份来源"上栽过多次（同一上限不同源 / 对象只构造一次）。
#:   模块内状态天然只有**一份**，不会出现"面板显示一套、日志里另一套"。
#:
#: ★ 为什么**不复算**：``config_gaps()`` 要读策略 / 平台实例 / 存储，
#:   而且**结果会随运行期漂移**（例如平台实例是启动后 30 秒才就绪的，
#:   见 ``platform_feature._platform_scope_watchdog``）。面板上要回答的是
#:   "**启动那一刻**报了什么" —— 复算会与日志里那几句不一致，
#:   那正是本项目明令禁止的"两处各算一遍"。所以要一并显示**取样时刻**。
_LAST_NOTES: list[str] = []
_LAST_PROBLEMS: list[str] = []
_LAST_NOTES_AT: float = 0.0


def startup_notes() -> dict[str, Any]:
    """给面板的**只读快照**：本次启动自检的结论（问题 / 提示）与取样时刻。

    ``problems`` 与 ``notes`` 都为空表示"启动时没发现问题"**或**"自检还没跑完"。
    调用方**不必**区分这两种：都是"没有要给你看的东西"，渲染成空白即可。
    """
    return {
        "problems": list(_LAST_PROBLEMS),
        "notes": list(_LAST_NOTES),
        "taken_at": float(_LAST_NOTES_AT),
    }


def _now(services: Mapping[str, Any]) -> float:
    """取样时刻。优先用可注入的 ``services["clock"]``（测试要能钉住时间）。"""
    clock = services.get("clock")
    if callable(clock):
        try:
            return float(clock())
        except Exception:
            pass
    return time.time()


async def _run(services: Mapping[str, Any]) -> None:
    settings = services.get("settings")
    #: ★ **分开打**：真问题走 warning（⚠️），功能状态说明走 info（ℹ️）。
    #: 混成一条通道会让"正常开启的功能"看起来像故障 —— 用户 2026-10-16 明确提过这一点。
    problems, notes = split_report(config_gaps(settings, services))
    for gap in problems:
        _log.warning("[N-Guard] ⚠️ %s", gap)
    for note in notes:
        _log.info("[N-Guard] ℹ️ %s", note)
    #: ★ 存的就是上面**逐条打出去的那一份**（不重算）——
    #: 面板与日志必须同源；否则"日志说 A、面板说 B"会让人查错方向。
    global _LAST_NOTES, _LAST_PROBLEMS, _LAST_NOTES_AT
    _LAST_NOTES = list(notes)
    _LAST_PROBLEMS = list(problems)
    _LAST_NOTES_AT = _now(services)


def install(ctx: FeatureContext) -> None:
    ctx.on_startup("startup_checks", _run)


STARTUP_CHECKS_FEATURE = FeatureSpec(
    name="startup_checks",
    install=install,
    description="启动自检：按「每群一份配置」的真实语义报告「配置到底会不会生效」",
)
