"""群内命令清单 —— 面板「群内命令」页与「打错命令」提示的**唯一数据源**。

为什么单独一个文件
------------------
"有哪些命令、谁能用、怎么用"这件事有两个消费者：

* 控制台面板的「群内命令」标签页（HTTP 路由 ``commands/list``）；
* 打错命令时的管理员提示（见 :mod:`features.command_hint`）。

（群内 ``群守卫帮助`` 命令自 2026-10-11 起**不再注册**；本模块保留
:class:`HelpCommand` 与 :func:`render_command_list`，供契约测试与提示逻辑复用。）

**所有消费者必须来自同一处。** 各写一份清单的话，加一条命令就得记得改两个地方，
迟早漂移 —— 表现为"面板上有、提示里没有"或反过来。所以这里把注册表的
``describe()`` 包一层，谁都不许再手抄命令名。

零硬编码
--------
本模块**不含任何命令名**。清单完全来自 ``CommandRegistry.describe()``；
连"这条命令需要管理员"的判断也不做 —— 那是注册表按 ``admin_only`` 给的人话
（``WHO_ADMIN`` / ``WHO_ANYONE``）。前端只负责把后端给的字符串画出来。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.commands import CommandContext
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger

_log = get_logger()

#: 触发方式说明（后端给，前端照画）。刻意讲清"不必 @"与"不必 /"，
#: 因为旧项目里用户问得最多的就是"为什么我发了没反应"。
HOW_TO_TRIGGER: tuple[str, ...] = (
    "以命令开头就会触发（不必 @机器人，也不必加 /）",
    "命令后面可以接参数或闲聊，例如「群守卫我是谁 看看我是谁」",
    "私聊只响应绑定类命令（群守卫新建绑定 / 群守卫撤销绑定）；其余命令只在群里生效",
    "绑定码是个例外：那是一串裸码，在目标群里发出来就自动识别",
)

#: 权限口径的唯一人话表述。与 ``core.commands.is_admin`` 保持同一口径：
#: **超级管理员 / 平台群角色（群主·管理员）/ 本群管理员名单 / 全局管理员名单**；
#: 判定的是发消息的人。
PERMISSION_RULE = (
    "管理员 = 超级管理员，或群主 / 群管理员，或「本群管理员名单」/「全局管理员名单」里的人；"
    "判定依据是发消息的人，不是机器人自己。"
)

#: 群内回复的长度上限。QQ 群消息有长度限制，命令清单若无限增长会刷屏。
#: 取 900：足以放下当前全部命令，又留足余量给未来的几条。
_MAX_REPLY_CHARS = 900


class CommandCatalog:
    """命令清单的取数入口。持有**活的注册表**，运行期再取数。"""

    def __init__(self, registry: Any = None) -> None:
        self._registry = registry

    def attach(self, registry: Any) -> None:
        """绑定注册表。

        必须绑**对象本身**而不是它的快照：命令在装配期陆续注册，
        哪条先注册哪条后注册会变；运行期再 ``describe()`` 才能保证
        清单永远是"全部命令"，不依赖创建时机。
        """
        self._registry = registry

    def describe(self) -> list[dict[str, Any]]:
        registry = self._registry
        getter = getattr(registry, "describe", None)
        if not callable(getter):
            return []
        try:
            return list(getter())
        except Exception as exc:
            # 取数失败不该让整页/整条回复崩掉，但也不能静默 —— 记一条。
            _log.warning("[N-Guard] 读取命令清单失败：%s", type(exc).__name__)
            return []

    def view(self) -> dict[str, Any]:
        """面板 ``commands/list`` 的响应体。"""
        commands = [
            {
                **row,
                "summary": _brief(str(row.get("help") or "")).replace("**", ""),
                "permission_label": _who_label(row),
            }
            for row in self.describe()
            if isinstance(row, Mapping)
        ]
        return {
            "commands": commands,
            "how_to_trigger": list(HOW_TO_TRIGGER),
            "permission_rule": PERMISSION_RULE,
        }


async def build_commands(services: Mapping[str, Any]) -> dict[str, Any]:
    """面板视图：命令清单 + 触发说明 + 权限口径。"""
    catalog = services.get("command_catalog")
    if catalog is None:
        # 服务未装配时也给出静态说明，而不是一个 404/空白页
        return {
            "commands": [],
            "how_to_trigger": list(HOW_TO_TRIGGER),
            "permission_rule": PERMISSION_RULE,
        }
    return catalog.view()


def _brief(help_text: str) -> str:
    """把 ``用法：xxx —— 说明`` 压成只留说明的**一句话**。"""
    text = str(help_text or "").strip()
    for sep in ("——", "—"):
        if sep in text:
            return text.split(sep, 1)[1].strip()
    return text


def render_command_list(catalog: "CommandCatalog") -> str:
    """把命令清单渲染成群内可读的一段文本。

    ★ 抽成公共函数（2026-10-11）：这段原来只属于 ``群守卫帮助``，
    而该命令已按用户要求**删除**；但"列出可用命令"这件事还有两个用处 ——
    打错命令时的提示（见 :mod:`features.command_hint`）与面板的「群内命令」页。
    **一份实现、一处维护**（抄第二份必然与清单漂移）。
    """
    rows = catalog.describe()
    lines = ["【N-Guard 命令】"]
    if not rows:
        lines.append("（暂时读不到命令清单，请检查插件日志）")
    for row in rows:
        name = str(row.get("name") or "")
        aliases = row.get("aliases") or []
        suffix = ("（别名：" + "、".join(str(a) for a in aliases) + "）") if aliases else ""
        who = _who_label(row)
        lines.append(f"· {name}{suffix}　[{who}]　{_brief(str(row.get('help') or ''))}")
    lines.append("")
    lines.append("触发：" + HOW_TO_TRIGGER[0])
    lines.append("权限：" + PERMISSION_RULE)
    return _clamp(lines)


def _who_label(row: Mapping[str, Any]) -> str:
    """权限标签：超级管理员 > 管理员 > 所有人（三层口径与 ``core.commands`` 一致）。"""
    if row.get("super_admin_only"):
        return "超级管理员"
    if row.get("admin_only"):
        return "管理员"
    return "所有人"


class HelpCommand:
    """`群守卫帮助` —— 在群里回一份**从注册表生成**的命令清单。

    ⚠️ **2026-10-11 起不再注册**（用户要求精简群内命令）。
    这个类保留只为两件事：① 契约测试仍能对着它断言渲染逻辑；
    ② 渲染已经抽成 :func:`render_command_list`，被"打错提示"复用。
    """

    name = "群守卫帮助"
    aliases = ()
    admin_only = False
    pattern = None
    help = "用法：群守卫帮助 —— 列出群内全部命令与权限"
    #: 详细说明（面板「群内命令」页会显示）。
    detail = (
        "列出群里能用的**全部命令**与各自权限（谁能用）。在群里直接发即可，任何人可用。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫帮助",
    )

    def __init__(self, catalog: CommandCatalog) -> None:
        self._catalog = catalog

    async def run(self, ctx: CommandContext) -> str:
        return render_command_list(self._catalog)


def _clamp(lines: list[str]) -> str:
    """把清单压进长度上限；超了就截断**并说明**（不许静默砍掉）。"""
    text = "\n".join(lines)
    if len(text) <= _MAX_REPLY_CHARS:
        return text
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > _MAX_REPLY_CHARS - 40:
            kept.append(
                f"…（还有 {len(lines) - len(kept)} 行没放下，完整清单见控制台「群内命令」页）"
            )
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("command_catalog", _build_catalog)


def _build_catalog(_services: Mapping[str, Any]) -> CommandCatalog:
    # 这里只造一个空壳；真正的注册表在 install 阶段 attach 进来
    # （那时 ctx.commands 才是最终那个对象）。
    return CommandCatalog()


def install(ctx: FeatureContext) -> None:
    catalog = ctx.service("command_catalog")
    if catalog is None:
        ctx.warn("命令清单服务不可用，面板「群内命令」页将读不到清单")
        return
    # 绑活注册表：命令在整个装配期陆续注册，运行期取数才拿得全。
    catalog.attach(ctx.commands)
    #: ⚠️ 2026-10-11 起**不再注册群内 `群守卫帮助` 命令**（用户要求精简）。
    #: 但**目录服务保留** —— 面板的「群内命令」页要读它；打错命令时的提示也要用它列清单。
    #: （删的只是"群里发帮助"这个入口，不是"知道有哪些命令"的能力。）


COMMAND_CATALOG_FEATURE = FeatureSpec(
    name="command_catalog",
    provide=provide,
    install=install,
    description="群内命令清单：面板「群内命令」页与打错命令提示共用的唯一数据源",
)


__all__ = [
    "COMMAND_CATALOG_FEATURE",
    "HOW_TO_TRIGGER",
    "PERMISSION_RULE",
    "CommandCatalog",
    "HelpCommand",
    "build_commands",
    "install",
    "provide",
]
