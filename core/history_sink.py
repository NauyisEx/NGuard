"""把「插件看到的每一条消息」写进上下文历史 —— **与判定无关**。

为什么需要它（真机教训，2026-10-04）
------------------------------------
用户报「为什么现在完全不撤回了」。日志给出完整因果链：

```
02:24:16  原因=dedup_hit:d4743895…  内容=习    ← 复读去重拦在分发层
02:24:17  原因=dedup_hit:03aeb7c7…  内容=近    ← 复读去重拦在分发层
02:24:28  已审核（判定=不违规）     内容=平    ← 判它时历史是空的
```

**复读去重** 与 **上下文审核** 的目标本来就冲突：
前者要"同一条内容只审一次"，后者要"每一条都在历史里才拼得出来"。

而当时的实现把**记账写在阶段层**（``ContextCollectStage`` 里 ``history.remember``），
分发门（``CacheGate`` priority=50）在**阶段之前**就 ``IGNORE`` 返回了 ——
于是被跳过的消息**既没送审、也没进历史**。判最后一条时上下文是空的，
模型看不到前两条，只能判"不违规"，连带撤回自然无从谈起。

**"跳过"与"不参与"是两件事。** 去重跳过的是**判定**，不是**事实**。
把"我跳过了"实现成"这条消息不存在"，所有依赖**消息序列**的功能
（上下文拼装、连带撤回、违规计数）就全部失真。

所以：**记账点前移到分发之前** —— 零信任校验一过就写历史，
之后无论它被哪道门拦下、还是走完流水线，它都已经在历史里了。

为什么单独一个模块
------------------
``core/pipeline.py`` 是主干，贴着行数预算；而这里只有"取服务 + 兜异常"一件事。
按项目纪律「逻辑膨胀要拆分，不抬预算」，也为了让"记账点"这件事有一个
**唯一的、可被测试直接指着的地方**。
"""

from __future__ import annotations

from typing import Any, Mapping

from .log import get_logger

_log = get_logger()


def remember_message(
    services: Mapping[str, Any] | None, envelope: Any, *, policy: Any = None
) -> bool:
    """把这条消息记进上下文历史。返回 ``False`` **只表示记账失败**。

    三种情况：

    * 没有 ``history`` 服务（嵌入式调用 / 单测）→ 返回 ``True``：
      这里没有"失败"，只是无事可做 —— 返回 False 会让调用方误计一次跳过；
    * 记账成功 → ``True``；
    * 记账抛异常 → ``False``（调用方**必须**计数并留痕：
      静默吞掉会让"上下文审核莫名其妙不生效"变成查不出来的问题）。

    刻意**不在这里判断"该不该记"**：去重命中、被豁免、未配置的群……
    这些消息**都应当**留在历史里。判断"要不要审"是分发层的事，
    "这条消息存在过"是事实层的事，两者不该互相污染。
    """
    history = services.get("history") if isinstance(services, Mapping) else None
    if history is None:
        return True
    try:
        keep_count = int(getattr(policy, "context_message_count", 0) or 0) if policy is not None else 0
        keep_ttl = int(getattr(policy, "context_window_seconds", 0) or 0) if policy is not None else 0
        try:
            history.remember(envelope, keep_count=keep_count, keep_ttl=keep_ttl)
        except TypeError:
            history.remember(envelope)
    except Exception as exc:
        _log.warning("[N-Guard] 记入上下文历史失败：%s", type(exc).__name__)
        return False
    return True


__all__ = ["remember_message"]
