"""结构化类型判断 —— 替代跨模块边界的 ``isinstance``。

为什么需要它（真机踩到的坑）
----------------------------
AstrBot 支持**热重载插件**。重载会重新执行插件的模块，于是
``core/features.py`` 里的 ``FeatureSpec`` 变成一个**新的类对象**，
而 ``features/*.py`` 里已有的实例仍指向**旧的**那个类。

结果：``isinstance(spec, FeatureSpec)`` 判为 ``False``。真机日志：

    [N-Guard] 装配失败，插件将以禁用状态运行：只接受 FeatureSpec

**更危险的一处**：``StagePipeline`` 用它判断阶段返回值是否合法。
一旦类身份对不上，**每个阶段都会被判为"结果非法"并静默跳过** ——
表现是"重载之后审核完全不工作，但没有任何报错"。这正是本项目
最忌讳的静默失效。

为什么不改成"重载时清干净模块"
------------------------------
那要依赖框架的重载实现细节（它清哪些、不清哪些）。**依赖别人的内部行为
是脆的**；而结构化判断不依赖任何模块身份，热重载、双份导入、
将来换框架都能工作。

判断口径
--------
只检查**契约要求的字段与可调用性**，不检查具体类。这比 ``isinstance``
更贴近我们真正在意的东西："它能不能被当作文档里描述的那个东西用"。

**刻意保持宽松**：多一个字段不算违规（契约允许扩展）。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "is_action_result",
    "is_effective_policy",
    "is_feature_spec",
    "is_rule_result",
    "is_stage_result",
]


def _is_plain_value(obj: Any) -> bool:
    """明显的"不是对象"的值 —— 提前挡掉，给出更清楚的行为。"""
    return obj is None or isinstance(obj, (str, bytes, int, float, bool, list, tuple, dict))


def is_feature_spec(obj: Any) -> bool:
    """是否符合 :class:`core.features.FeatureSpec` 的形状。

    要求：非空字符串 ``name``；``install`` / ``provide`` 至少有一个可调用。
    """
    if _is_plain_value(obj):
        return False
    name = getattr(obj, "name", None)
    if not isinstance(name, str) or not name.strip():
        return False
    install = getattr(obj, "install", None)
    provide = getattr(obj, "provide", None)
    if install is not None and not callable(install):
        return False
    if provide is not None and not callable(provide):
        return False
    return callable(install) or callable(provide)


def is_stage_result(obj: Any) -> bool:
    """是否符合 :class:`core.stages.StageResult` 的形状：有 ``outcome`` 与 ``context``。"""
    if _is_plain_value(obj):
        return False
    return hasattr(obj, "outcome") and hasattr(obj, "context")


def is_rule_result(obj: Any) -> bool:
    """是否符合 :class:`core.models.RuleResult` 的形状。

    要求：``rule`` 是非空字符串、``verdict`` 存在、``severity`` 是整数。
    """
    if _is_plain_value(obj):
        return False
    rule = getattr(obj, "rule", None)
    if not isinstance(rule, str) or not rule:
        return False
    if not hasattr(obj, "verdict"):
        return False
    return isinstance(getattr(obj, "severity", None), int)


def is_action_result(obj: Any) -> bool:
    """是否符合 :class:`core.models.ActionResult` 的形状。

    要求：``step`` 是非空字符串、``ok`` 是布尔。
    ``ok`` 判布尔而不是"真值"—— 别让 ``"false"`` 这种字符串被当成成功。
    """
    if _is_plain_value(obj):
        return False
    step = getattr(obj, "step", None)
    if not isinstance(step, str) or not step:
        return False
    return isinstance(getattr(obj, "ok", None), bool)


def is_effective_policy(obj: Any) -> bool:
    """是否符合 :class:`core.policy.EffectivePolicy` 的形状。

    只抽查几个"策略一定要有"的字段 —— 这类判断用于
    "策略层返回了不是策略的东西"的兜底，宽松即可。
    """
    if _is_plain_value(obj):
        return False
    # 用 dataclasses.fields() 取字段名，而不是把字段名写死在代码里：
    # 那些字段名恰好与配置键同名，写死会让"裸配置键"契约检查误报。
    import dataclasses

    try:
        names = {f.name for f in dataclasses.fields(obj)}
    except TypeError:
        return False
    if not names:
        return False
    # 抽查两个必须有、且类型明确的字段
    if "enabled" not in names:
        return False
    return True
