"""装配执行器 —— 把 ``FeatureSpec`` 列表跑成 ``Assembled``。

为什么单独一个文件
------------------
``core/features.py`` 同时承载"**契约与数据类型**"（``FeatureContext`` /
``FeatureSpec`` / ``Assembled``）和"**执行装配**"（``FeatureRegistry``）两件事。
当功能数量增长时，前者是稳定的、后者是活跃的 —— 混在一起会让主干文件
被后者的增长拖着走，最终撞上行数预算。

拆分边界按"契约 vs 执行"划：``core/features.py`` 只声明"有什么"，
本文件负责"怎么跑"。

调用方只需要一行：

    assembled = FeatureRegistry(BUILTIN_FEATURES).build(base_services)
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .errors import AssemblyConflict
from .ducktype import is_feature_spec
from .features import Assembled, FeatureContext, FeatureSpec


class FeatureRegistry:
    """功能注册与装配。"""

    __slots__ = ("_specs",)

    def __init__(self, specs: Sequence[FeatureSpec] = ()) -> None:
        self._specs: list[FeatureSpec] = []
        self.register_all(specs)

    def register(self, spec: FeatureSpec) -> None:
        if not is_feature_spec(spec):
            raise TypeError("只接受 FeatureSpec")
        if not spec.name or not spec.name.strip():
            raise ValueError("功能必须有非空的 name")
        if spec.install is None and spec.provide is None:
            raise ValueError(f"功能 {spec.name} 既没有 provide 也没有 install")
        if spec.install is not None and not callable(spec.install):
            raise ValueError(f"功能 {spec.name} 的 install 不可调用")
        if spec.provide is not None and not callable(spec.provide):
            raise ValueError(f"功能 {spec.name} 的 provide 不可调用")
        if any(existing.name == spec.name for existing in self._specs):
            raise ValueError(f"功能名重复：{spec.name}")
        self._specs.append(spec)

    def register_all(self, specs: Sequence[FeatureSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self._specs)

    def build(self, services: Mapping[str, Any] | None = None) -> Assembled:
        """两阶段装配。

        单个功能失败**不会**中断整体装配 —— 它会被记进 ``warnings``，
        其余功能照常装配。理由是：插件不能因为一个可选功能出错就整个装不上。

        **但装配级冲突例外**：``AssemblyConflict``（两个功能抢同一个服务名、
        阶段名重复、锚点不存在）必须冒泡。它不属于"某个功能自己坏了" ——
        静默降级会让插件带着错误的服务或错位的阶段跑起来，而那是查不出来的。
        """
        ctx = FeatureContext(services=dict(services or {}))

        # ---- 阶段一：收集服务工厂 ------------------------------------------
        for spec in self._specs:
            if spec.provide is None:
                continue
            try:
                spec.provide(ctx)
            except AssemblyConflict:
                raise
            except Exception as exc:
                ctx.warn(f"功能 {spec.name} 的服务声明失败：{type(exc).__name__}: {exc}")

        # ---- 阶段一之半：按顺序解析服务 ------------------------------------
        # 顺序即依赖顺序：后面的工厂可以读到前面已解析出的服务。
        for name, factory in ctx.service_factories.items():
            try:
                ctx.services[name] = factory(ctx.services)
            except Exception as exc:
                ctx.warn(f"服务 {name} 构造失败：{type(exc).__name__}: {exc}")

        # ---- 阶段二：安装扩展点 --------------------------------------------
        disabled: dict[str, str] = {}
        for spec in self._specs:
            if spec.install is None:
                continue
            # 功能可能通过 ctx.disable() 声明"我被配置关闭了"。
            # 用占位键传递，这里换成真实的功能名 —— 这样按配置关闭的功能
            # **不会**被记进 features，启动自检也就不会谎报它在生效。
            ctx.disabled.clear()
            try:
                spec.install(ctx)
            except AssemblyConflict:
                # 装配级冲突同样不能被当成"这个功能自己坏了"吞掉
                raise
            except Exception as exc:
                ctx.warn(f"功能 {spec.name} 装配失败：{type(exc).__name__}: {exc}")
                continue
            if "__current__" in ctx.disabled:
                disabled[spec.name] = ctx.disabled.pop("__current__")
                continue
            ctx.features.append(spec.name)

        return Assembled(
            rules=ctx.rules,
            actions=tuple(ctx.actions),
            dispatchers=tuple(ctx.dispatchers),
            stages=tuple(ctx.stages),
            commands=ctx.commands,
            services=dict(ctx.services),
            startup=tuple(ctx.startup_hooks),
            background=tuple(ctx.background_tasks),
            policy_layers=tuple(ctx.policy_layers),
            disabled=tuple(disabled.items()),
            config_keys=tuple(ctx.config_keys),
            warnings=tuple(ctx.warnings),
            features=tuple(ctx.features),
        )


__all__ = ["FeatureRegistry"]
