"""群内命令清单 —— 面板「群内命令」页与「打错命令」提示的**唯一数据源**。

为什么单独一个文件
------------------
"有哪些命令、谁能用、怎么用"这件事有两个消费者：

* 控制台面板的「群内命令」标签页（HTTP 路由 ``commands/list``）；
* 打错命令时的管理员提示（见 :mod:`features.command_hint`）。

管理员在群里输入 ``群守卫帮助`` 时会收到一条简短的可用命令提示。
完整说明仍由控制台「群内命令」页提供。

**所有消费者必须来自同一处。** 各写一份清单的话，加一条命令就得记得改两个地方，
迟早漂移 —— 表现为"面板上有、提示里没有"或反过来。所以这里把注册表的
``describe()`` 包一层，谁都不许再手抄命令名。

清单来源
--------
可用命令清单完全来自 ``CommandRegistry.describe()``；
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
    "带参数的命令按本页示例填写",
    "管理员输入「群守卫帮助」会收到简短命令提示，完整用法见控制台「群内命令」页",
    "群绑定在控制台生成绑定码，再到目标群发送；绑定码是设置凭据，不是普通群命令",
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
            return [
                row
                for row in getter()
                if isinstance(row, Mapping) and row.get("catalog_visible", True)
            ]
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

    可用命令清单从同一注册表生成，并按功能分组。
    """
    rows = catalog.describe()
    lines = ["【N-Guard 命令】"]
    if not rows:
        lines.append("（暂时读不到命令清单，请检查插件日志）")
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if isinstance(row, Mapping):
            groups.setdefault(str(row.get("group") or "其他"), []).append(row)
    for group_name, group_rows in groups.items():
        lines.append(f"\n【{group_name}】")
        for row in group_rows:
            name = str(row.get("name") or "")
            aliases = row.get("aliases") or []
            suffix = ("（别名：" + "、".join(str(a) for a in aliases) + "）") if aliases else ""
            who = _who_label(row)
            lines.append(f"· {name}{suffix}　[{who}]　{_brief(str(row.get('help') or ''))}")
    lines.append("")
    lines.append("触发：" + HOW_TO_TRIGGER[0])
    lines.append("权限：" + PERMISSION_RULE)
    return _clamp(lines)


def render_command_hint(catalog: "CommandCatalog") -> str:
    """按功能分组，生成用于管理员命令提示的短清单。"""

    rows = catalog.describe()
    groups: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("pattern"):
            continue
        name = str(row.get("name") or "").strip()
        if name and name != "群守卫帮助":
            group = str(row.get("group") or "其他").strip() or "其他"
            groups.setdefault(group, []).append(name)
    if not groups:
        return "（暂时读不到可用命令，请查看控制台「群内命令」页）"
    lines = ["可用命令（群聊）："]
    for group, names in groups.items():
        line = f"{group}：" + "、".join(names)
        if sum(len(item) + 1 for item in lines) + len(line) > 520:
            lines.append("其余命令和参数示例见控制台「群内命令」页。")
            break
        lines.append(line)
    lines.append("完整用法见控制台「群内命令」页。")
    return "\n".join(lines)


def _who_label(row: Mapping[str, Any]) -> str:
    """权限标签：超级管理员 > 管理员 > 所有人（三层口径与 ``core.commands`` 一致）。"""
    if row.get("super_admin_only"):
        return "超级管理员"
    if row.get("admin_only"):
        return "管理员"
    return "所有人"


class HelpCommand:
    """兼容入口，渲染与错命令提示一致的短命令清单。"""

    name = "群守卫帮助"
    aliases = ()
    admin_only = False
    pattern = None
    help = "管理员输入群守卫帮助时会收到可用命令提示"
    #: 详细说明（面板「群内命令」页会显示）。
    detail = (
        "生成简短的分组命令提示。完整参数示例和权限见控制台「群内命令」页。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫帮助",
    )

    def __init__(self, catalog: CommandCatalog) -> None:
        self._catalog = catalog

    async def run(self, ctx: CommandContext) -> str:
        return render_command_hint(self._catalog)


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
    #: 命令清单供控制台目录和管理员的简短群内提示共同使用。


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
    "render_command_hint",
    "render_command_list",
]
