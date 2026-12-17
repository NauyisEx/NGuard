"""群成员名录功能 —— 提供 ``members`` 服务，把成员记账挂进主干。

为什么需要它（用户 2026-10-05 的诉求）
--------------------------------------
> 「QQ机器人能直接获取群内所有群成员的信息吗。我现在想批量设置群成员免审，
>   挨个艾特人太麻烦。能不能给一个页面，给我单个群的批量群成员信息？
>   然后你直接从中点击选择，就可以设置这个人在该群的免审。」

**平台不给成员列表**（`GET /v2/groups/{openid}/members` 内邀中，仅白名单；
见 ``docs/PLATFORM-CAPABILITY.md`` §9.4），框架层唯一有的那条在 NapCat
私有限定接口上，而本项目**明确放弃**了它。

所以改走一条平台没堵死的路：**从到达的消息里积累**。
每条群消息都带 ``sender_ref`` + ``sender_name``，于是"发过言的人"会被自动记下。
用户的痛点（不必挨个 @ 人）由此解决 —— 活跃的人本来就在列表里。

⚠️ **边界必须写在页面上**：这是**发过言的成员**，不是全部成员。
把"见过的"说成"全部"会让用户按错误的名单做决策，那比不提供更糟。

记账点为什么在**分发之前**
--------------------------
与 :mod:`core.history_sink` 完全同因：去重 / 豁免 / 未配置群这些门都在
**阶段之前**返回。若记账写在阶段里，那些被跳过的消息里的人就**不会进名录** ——
而"被跳过"恰恰是最常见的情况（复读、豁免成员刷屏）。

**"跳过判定"不等于"这个人没出现过"。** 所以记账点与历史记账并列，
都在零信任校验之后、所有门之前。

配置
----
* ``members_enabled`` —— 总开关（默认开）。关掉后不记也不刷，行为与改造前一致；
* ``advanced.members_flush_after`` / ``members_flush_interval_seconds`` —— 刷盘节奏；
* ``advanced.members_max_rows`` —— 名录条数上限。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from infra.member_registry import (
    DEFAULT_FLUSH_AFTER,
    DEFAULT_FLUSH_INTERVAL,
    MemberRegistry,
)
from infra.storage_members import DEFAULT_MAX_ROWS

_log = get_logger()

MEMBER_CONFIG_KEYS: tuple[str, ...] = (
    keys.MEMBERS_ENABLED,
    keys.ADV_MEMBERS_FLUSH_AFTER,
    keys.ADV_MEMBERS_FLUSH_INTERVAL,
    keys.ADV_MEMBERS_MAX_ROWS,
)


def _build_members(services: Mapping[str, Any]) -> MemberRegistry:
    settings = services.get("settings")
    enabled = True
    flush_after = DEFAULT_FLUSH_AFTER
    flush_interval = DEFAULT_FLUSH_INTERVAL
    if settings is not None:
        enabled = settings.get_bool(keys.MEMBERS_ENABLED, True)
        flush_after = settings.get_int(
            keys.ADV_MEMBERS_FLUSH_AFTER, DEFAULT_FLUSH_AFTER, minimum=1)
        flush_interval = settings.get_float(
            keys.ADV_MEMBERS_FLUSH_INTERVAL, DEFAULT_FLUSH_INTERVAL,
            minimum=1.0,
        )
    return MemberRegistry(
        services.get("store"),
        flush_after=flush_after,
        flush_interval=flush_interval,
        enabled=enabled,
        clock=services.get("clock"),
    )


def provide(ctx: FeatureContext) -> None:
    ctx.provide("members", _build_members)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*MEMBER_CONFIG_KEYS)

    async def _startup(services: Mapping[str, Any]) -> None:
        registry = services.get("members")
        if registry is None:
            return
        if not registry.enabled:
            _log.info("[N-Guard] 群成员名录已按配置关闭（面板「群成员」页将为空）")
            return
        if registry.degraded:
            # **必须说出来**：否则用户会在面板上看到一个永远空的列表，
            # 而原因是"存储没就绪"（不是"还没人说话"）。
            _log.warning(
                "[N-Guard] ⚠️ 群成员名录已开启，但存储未就绪 —— "
                "记账只在内存里，重启即丢，面板「群成员」页会是空的。"
            )

    ctx.on_startup("members", _startup)


MEMBERS_FEATURE = FeatureSpec(
    name="members",
    provide=provide,
    install=install,
    description="群成员名录：从消息里积累「见过的成员」，供面板批量设置免审",
)


__all__ = [
    "MEMBER_CONFIG_KEYS",
    "MEMBERS_FEATURE",
    "provide",
    "install",
]
