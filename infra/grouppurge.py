"""清理「已经不存在于插件里的分群覆盖字段」。

为什么需要它
------------
`group_policies` 表里可能留着一些字段名**已经不在** :data:`infra.groupfields.FIELD_SPECS`
里的行 —— 来源有两个：手改过库、或者某个配置项在升级中被删掉
（例如 `link_enabled` 随"链接审查"整条通道一起删除了）。

这些行**永远不可能生效**（运行时只认 `FIELD_SPECS`）。原来的做法是每次启动
打一条 warning 然后忽略 —— 看起来"没有静默"，但**每次启动都刷同样的告警**，
久了大家就学会忽略 warning，那比不告警更糟。

所以改成：**读完统一清掉，并明确记下删了什么**。
删掉它们并不违背"禁止静默失效" —— 那段 INFO 日志就是痕迹，而且这些字段
在功能层面早已不存在，留着只是死数据。

**单独一个模块的理由**：`infra/grouppolicy.py` 贴着 400 行预算，
按项目规矩"逻辑膨胀要拆文件，不抬预算"。
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from core.log import get_logger

_log = get_logger()

#: 一次最多清理多少条 —— 防止一个被改坏的库让启动变慢。
#: 超出的部分**留到下次启动继续清**（不是丢弃：它们本来就不生效，
#: 而且每次启动都会重新收集，最终会清干净）。
MAX_PURGE_PER_RUN = 500


async def purge_stale_fields(
    store: Any, stale: Sequence[tuple[str, str]], *, limit: int = MAX_PURGE_PER_RUN
) -> int:
    """删掉这些 ``(群标识, 字段名)`` 覆盖行，返回真正删掉的条数。

    * 存储不可用 / 某一条删失败 → 记 warning 后继续（**不抛异常**，
      启动流程不能被它拦住）；
    * 返回的是**真实删除条数**，不是"尝试条数" —— 调用方据此打日志，
      不允许出现"说清了 3 条其实一条没删"。
    """
    if not stale:
        return 0
    lister = getattr(store, "unset_group_policy", None)
    if not callable(lister):
        _log.warning("[N-Guard] 存储不支持清理废弃分群字段，跳过（它们本来也不生效）")
        return 0

    removed = 0
    failed = 0
    for group, field in list(stale)[: max(1, int(limit))]:
        try:
            removed += int(await lister(group, field) or 0)
        except Exception as exc:
            failed += 1
            _log.warning(
                "[N-Guard] 清理废弃分群字段失败：%s=%s（%s）",
                field,
                str(group)[:12],
                type(exc).__name__,
            )

    names: Iterable[str] = sorted({f for _g, f in stale})
    _log.info(
        "[N-Guard] 已清理 %d 条已废弃的分群字段（插件里已经没有这一项了）：%s%s",
        removed,
        "、".join(names)[:200],
        f"；另有 {failed} 条清理失败（见上面的 warning）" if failed else "",
    )
    return removed


__all__ = ["MAX_PURGE_PER_RUN", "purge_stale_fields"]
