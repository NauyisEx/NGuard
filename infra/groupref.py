"""群标识（``group_ref``）的**身份纪律** —— 不许再出现"谁都认领不了"的配置。

真机事故（2026-10-03，用户当场质问「绑定了为什么不按模板生效」）
----------------------------------------------------------------
``group_policies`` 里躺着一份 29 项的群配置，而它用的群标识比绑定记录里的
**短了 8 位**（24 位 vs 32 位）：

* ``GroupPolicy.is_configured()`` 判 false —— 两边压根不是同一个字符串；
* ``ConfiguredGate`` 于是把该群消息全部按 ``group_not_configured`` 拦下；
* 面板看着像"配好了"、库里也确实有数据，**但一个字都不生效**。

最糟的是**它全程静默**：没有一条日志、没有一个计数指出"你写进了一个
谁也不认领的标识"。这正是本项目最忌讳的失效类型（静默失效）。

本模块因此只做两件事，两件都服务于"让错配不可能静默"：

1. :func:`near_miss_refs` —— 库里那份配置是不是**本来想写给这个群**（前缀关系）。
   分发门用它把"未配置"细分成 ``ref_mismatch``，面板计数里立刻看得见；
2. :func:`binding_state` —— 问存储层"这个群标识有没有绑定记录"。
   写入侧用它**拒绝**孤儿配置：宁可当场报错，也不要写一份没人用的数据。

为什么不自动改写（不做"聪明的修复"）
------------------------------------
前缀关系只是**高度可疑**，不是证据。自动改写用户数据一旦猜错，就是把
配置悄悄搬到一个陌生的群上 —— 比不修更危险。所以这里只**报告**，
把决定权留给看得见的人。
"""

from __future__ import annotations

from typing import Any, Iterable

from core.log import get_logger

_log = get_logger()

#: 写入侧拒绝孤儿配置时给出的**可执行**原因（面板与群内命令都直接显示它）。
UNBOUND_REASON = (
    "这个群标识还没有绑定记录（身份未建立）—— 配置写进去也不会被用到。"
    "请先在本群发一次绑定码，等它变成「已绑定」再配置。"
)


def near_miss_refs(
    configured: Iterable[str] | None,
    group_ref: str,
    *,
    limit: int = 4,
) -> tuple[str, ...]:
    """从已配置的群标识里找出"疑似同一个群"的那些（**互相为前缀**）。

    ``configured`` 通常取自 :attr:`infra.grouppolicy.GroupPolicyLayer.groups`。
    返回去重后的元组（升序，至多 ``limit`` 个）—— 顺序稳定才能写进测试。
    """
    target = str(group_ref or "").strip()
    if not target:
        return ()
    hits: set[str] = set()
    for raw in configured or ():
        other = str(raw or "").strip()
        if not other or other == target:
            continue
        if other.startswith(target) or target.startswith(other):
            hits.add(other)
    return tuple(sorted(hits)[: max(1, int(limit))])


async def binding_state(store: Any, group_ref: str) -> bool | None:
    """这个群标识有没有一条**生效中**的绑定？

    三态是刻意的 —— "不知道"必须和"没有"分开，否则一旦存储层没提供判据，
    我们就会把**所有**合法写入都拒掉：

    * ``True``  —— 有绑定，放行；
    * ``False`` —— 没有绑定，**应当拒绝**（写了也不会生效）；
    * ``None``  —— 判不了（存储未就绪 / 没有该判据 / 查询出错），
      **按放行处理**并留一条日志；宁可放过，也不要因为判不出来就拦住正常操作。
    """
    probe = getattr(store, "is_group_bound", None)
    if not callable(probe):
        return None
    try:
        return await probe(str(group_ref or "").strip())
    except Exception as exc:
        _log.warning("[N-Guard] 核对群绑定失败（本次不拦写入）：%s", type(exc).__name__)
        return None


__all__ = ["UNBOUND_REASON", "binding_state", "near_miss_refs"]
