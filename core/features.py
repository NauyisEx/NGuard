"""功能装配 —— 三级扩展点的统一入口。

两阶段装配
----------
一个功能需要的东西分两类，因此装配也分两阶段：

1. **服务工厂阶段**：功能声明「我需要一个叫 xxx 的服务，它是这样造的」。
   框架按顺序解析，先造好的服务可以被后面的工厂读取（因此存在依赖顺序）。
2. **扩展点安装阶段**：功能把规则 / 动作 / 分发器 / 阶段 / 命令挂上去。
   此时服务已经就绪，阶段可以直接拿到它需要的端口。

为什么必须分两阶段
------------------
旧模型下服务由 ``main.py`` 手工创建。于是每加一个需要新服务的功能
（去重缓存、图片缓存、报告队列…），都**必须去改主干** ——
这正好违反本项目的第一条目标「加功能不改主干」。

分两阶段之后，``main.py`` 只提供必要的框架入口（配置、框架上下文、数据目录与生命周期门），
其余服务全部由功能自带。加服务不再触碰主干。

``main.py`` 的调用因此被压缩成一行：

    assembled = FeatureRegistry(BUILTIN_FEATURES).build(base_services)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

from .commands import Command, CommandRegistry
from .errors import AssemblyConflict
from .registry import RuleRegistry

#: 服务工厂：接收「当前已解析出的服务集合」，返回一个新服务实例。
ServiceFactory = Callable[[Mapping[str, Any]], Any]

#: 启动钩子：在装配完成后、插件开始处理消息前调用（可以 await，例如建库建表）。
StartupHook = Callable[[Mapping[str, Any]], Awaitable[None]]

#: 后台任务工厂：返回一个**长驻**协程（内部自带循环与取消处理）。
#:
#: 由主干在 ``initialize`` 时调度、在 ``terminate`` 时取消。
#: 功能自带后台任务（定期清理、离线探测、报告投递）都走这个契约 ——
#: 否则"启动一个循环任务"就会变成又一个必须改主干的理由。
BackgroundFactory = Callable[[], Awaitable[None]]


@dataclass
class FeatureContext:
    """装配期的可写上下文。

    刻意做成可变对象：装配是一次性的、单线程的、启动阶段的行为，
    可变在这里比"层层派生新装配上下文"清晰得多。
    运行期（阶段之间）的不可变约束不受影响。
    """

    services: dict[str, Any] = field(default_factory=dict)
    rules: RuleRegistry = field(default_factory=RuleRegistry)
    actions: list[Any] = field(default_factory=list)
    dispatchers: list[Any] = field(default_factory=list)
    stages: list[Any] = field(default_factory=list)
    commands: CommandRegistry = field(default_factory=CommandRegistry)
    config_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    features: list[str] = field(default_factory=list)

    #: 服务工厂与启动钩子（阶段一收集，阶段二之前解析）。
    service_factories: dict[str, ServiceFactory] = field(default_factory=dict)
    startup_hooks: list[tuple[str, StartupHook]] = field(default_factory=list)
    background_tasks: list[tuple[str, BackgroundFactory]] = field(default_factory=list)

    #: 策略层（阶段二挂载）。见 :meth:`add_policy_layer`。
    policy_layers: list[Any] = field(default_factory=list)

    #: 被功能**主动关闭**的记录（功能名 → 原因）。
    #:
    #: 有些功能会因配置关闭而提前 return。如果只是 return，装配器仍会把它记进
    #: ``features`` —— 于是启动自检会**谎报该功能在生效**。
    #: 所以关闭必须走 :meth:`disable` 显式登记。
    disabled: dict[str, str] = field(default_factory=dict)

    # -- 服务（阶段一）------------------------------------------------------

    def provide(self, name: str, factory: ServiceFactory) -> None:
        """声明一个服务工厂。

        Args:
            name: 服务名。功能之间通过这个名字互相引用（例如阶段读 ``services["store"]``）。
            factory: 接收已解析服务集合，返回服务实例。

        Raises:
            AssemblyConflict: 服务名重复。**刻意在装配阶段就炸** ——
                静默覆盖会让"我的功能拿到的到底是谁的 store"变成一个查不出来的问题。
        """
        if not isinstance(name, str) or not name.strip():
            raise AssemblyConflict("服务名不能为空")
        key = name.strip()
        if key in self.service_factories or key in self.services:
            raise AssemblyConflict(f"服务名重复：{key}")
        if not callable(factory):
            raise AssemblyConflict(f"服务 {key} 的工厂不可调用")
        self.service_factories[key] = factory

    def on_startup(self, name: str, hook: StartupHook) -> None:
        """注册一个启动钩子（可以 await）。

        典型用途：建库建表、加载落盘数据。
        **钩子失败不会阻止插件启动**，只会记一条告警。
        """
        if callable(hook):
            self.startup_hooks.append((str(name), hook))

    def on_background(self, name: str, factory: BackgroundFactory) -> None:
        """注册一个后台长驻任务。

        ``factory()`` 应返回一个**不会自己结束**的协程（内部是 ``while True`` 循环），
        并正确让 ``asyncio.CancelledError`` 冒泡出来（不要吞掉它）。

        主干负责调度与取消；功能不需要知道"谁在管我"。
        """
        if callable(factory):
            self.background_tasks.append((str(name), factory))

    def service(self, name: str, default: Any = None) -> Any:
        return self.services.get(name, default)

    def require(self, name: str) -> Any:
        """取一个**必需**服务；缺失时抛错（装配阶段就该发现的问题）。"""
        if name not in self.services:
            raise KeyError(f"缺少必需服务：{name}")
        return self.services[name]

    # -- 扩展点（阶段二）----------------------------------------------------

    def add_rule(self, rule: Any) -> None:
        self.rules.register(rule)

    def add_action(self, action: Any) -> None:
        self.actions.append(action)

    def add_dispatcher(self, dispatcher: Any) -> None:
        self.dispatchers.append(dispatcher)

    def add_stage(self, stage: Any, *, after: str | None = None, before: str | None = None) -> None:
        """挂载一个处理阶段。

        默认**追加到末尾**；但有些阶段必须插在特定位置 —— 例如上下文采集
        必须插在「采集」之后、「判定」之前（否则模型拿不到上下文）。

        如果只支持追加，这类功能就只能去改核心代码，扩展点等于白设。

        Args:
            after: 插到该名字的阶段**之后**。
            before: 插到该名字的阶段**之前**。

        **同锚点平局规则**：多个功能都插在同一个锚点之后时，
        **后注册的功能更靠近锚点**（即立即插入锚点之后，把先注册的往后挤）。
        这条规则是确定的，但它意味着"同锚点"的功能之间顺序由注册顺序决定 ——
        因此**如果两个功能的先后顺序有意义，不要用同一个锚点**，
        应当让后者的锚点指向前者的阶段名。

        Raises:
            AssemblyConflict: 阶段名为空 / 重复，或锚点不存在。
                锚点不存在属于**装配错误**，必须当场暴露 ——
                静默追加到末尾会让"上下文审核没生效"变成一个查不出来的问题。
        """
        name = str(getattr(stage, "name", "") or "")
        if not name:
            raise AssemblyConflict("阶段必须有非空的 name")
        if any(str(getattr(s, "name", "") or "") == name for s in self.stages):
            raise AssemblyConflict(f"阶段名重复：{name}")
        if after is not None and before is not None:
            raise AssemblyConflict(f"阶段 {name} 的 after 与 before 不能同时指定")

        if after is None and before is None:
            self.stages.append(stage)
            return

        anchor = after if after is not None else before
        index = next(
            (
                position
                for position, existing in enumerate(self.stages)
                if str(getattr(existing, "name", "") or "") == anchor
            ),
            None,
        )
        if index is None:
            raise AssemblyConflict(
                f"阶段 {name} 的锚点不存在：{anchor}（已注册阶段："
                f"{[str(getattr(s, 'name', '')) for s in self.stages]}）"
            )
        self.stages.insert(index + 1 if after is not None else index, stage)

    def add_command(self, command: Command) -> None:
        self.commands.register(command)

    def add_policy_layer(self, layer: Any) -> None:
        """挂载一个**策略层** —— 用来做分群覆盖、时段策略等"按上下文改配置"。

        为什么需要它：``EffectivePolicy`` 是流水线里**唯一**被读取的配置来源。
        如果功能不能往里注入一层，那"某群单独设更严的阈值"就只能去改主干。

        策略层是一个带 ``name`` 与 ``apply(policy, envelope, settings)`` 的对象；
        多个层按**注册顺序**依次叠加，后注册的覆盖先注册的。

        Raises:
            AssemblyConflict: 层不可用或名字重复 —— 静默跳过一个策略层
                会让"这个群的配置怎么没生效"变成查不出来的问题。
        """
        if layer is None or not callable(getattr(layer, "apply", None)):
            raise AssemblyConflict("策略层必须提供可调用的 apply(policy, envelope, settings)")
        name = str(getattr(layer, "name", "") or "")
        if not name:
            raise AssemblyConflict("策略层必须有非空的 name")
        if any(str(getattr(existing, "name", "") or "") == name for existing in self.policy_layers):
            raise AssemblyConflict(f"策略层名重复：{name}")
        self.policy_layers.append(layer)

    def declare_keys(self, *keys: str) -> None:
        """声明本功能消费的配置键（供契约测试核对）。"""
        for key in keys:
            if isinstance(key, str) and key and key not in self.config_keys:
                self.config_keys.append(key)

    def warn(self, message: str) -> None:
        text = str(message)
        if text and text not in self.warnings:
            self.warnings.append(text)

    def disable(self, reason: str = "") -> str:
        """声明「当前功能被主动关闭」，并返回功能名供调用方使用。

        **为什么不能只是 return**：装配器在 ``install`` 正常返回后会把这个功能
        记进 ``features``，于是启动自检会报「功能=…,pairing,…」——
        **而它其实是关的**。那是误导，属于本项目禁止的"假成功"。

        用法：在 ``install`` 里判断配置后调用 ``ctx.disable("未启用")`` 再 return。

        Returns:
            当前功能名（从 ``features`` 列表末尾取），便于调用方记日志。
        """
        name = self.features[-1] if self.features else ""
        # 装配器此时还没把本功能记进 features（它在 install 返回之后才记），
        # 因此这里用占位键，由装配器用 spec.name 覆盖 —— 见 core/assembly.py。
        self.disabled["__current__"] = str(reason or "已按配置关闭")
        return name


@dataclass(frozen=True)
class FeatureSpec:
    """一个功能的定义。

    ``provide`` 与 ``install`` 都是可选的，但至少要有一个。

    注意 ``provide`` 只声明**怎么造服务**，不负责造 —— 真正的构造发生在
    两阶段之间，由框架按顺序执行，这样服务之间的依赖顺序才是确定的。
    """

    name: str
    install: Callable[[FeatureContext], None] | None = None
    provide: Callable[[FeatureContext], None] | None = None
    description: str = ""


@dataclass(frozen=True)
class Assembled:
    """装配产物 —— 主干拿到它就够了。"""

    rules: RuleRegistry
    actions: tuple[Any, ...]
    dispatchers: tuple[Any, ...]
    stages: tuple[Any, ...]
    commands: CommandRegistry
    services: Mapping[str, Any]
    startup: tuple[tuple[str, StartupHook], ...]
    background: tuple[tuple[str, BackgroundFactory], ...]
    #: 策略层，由主干交给 ``GuardPipeline`` 的 ``PolicyResolver``。
    #: 空元组 = 只使用全局配置（默认）。
    policy_layers: tuple[Any, ...] = ()
    #: 被功能主动关闭的记录（功能名 → 原因）。启动自检据此如实报告。
    disabled: tuple[tuple[str, str], ...] = ()
    config_keys: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
