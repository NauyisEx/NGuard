"""群内命令通道 —— 基础设施部分（协议、注册表、权限判定）。

命令本身（具体有哪些命令）放在 ``features/commands.py``，
因为"有哪些命令"属于功能，而"命令怎么注册、怎么匹配、谁有权执行"属于地基。

匹配语义（沿用旧项目已被验证的规则，但在 2026-10-11 补了一条**必需**的收紧）：

* **命令名 + 参数成形** 才命中（不是全等匹配，也不是纯前缀）——
  见 :func:`arguments_shaped`。例：``群守卫禁言 60 @甲`` / ``群守卫状态`` 命中；
  ``群守卫禁言这帮人怎么这么说话`` **不命中**（参数不成形）。
  ★ 为什么必须收紧：命中之后流水线**立刻转命令通道、整条审查链不再跑**，
  纯前缀匹配会让**任何以命令名开头的发言都绕过审查**（2026-10-11 用户报的绕过通道，
  实测 29 个命令键全部可被普通发言吞掉）。详见 :func:`arguments_shaped` 的说明。
* 文本先做 NFKC 归一化（全角折半角），再按**最长优先**匹配，
  避免「群守卫」抢占「群守卫状态」；
* 允许命令前带 ``/`` 前缀；
* ⚠️ **允许命令前带 @ 提及**（2026-10-06 修，真机 bug）——
  见 :func:`strip_leading_mentions`。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from . import keys
from .models import MessageEnvelope, Role
from .policy import EffectivePolicy
from .validator import normalize_for_match

#: 开头的 **@ 提及**标记。两种形态都要认：
#:
#: * ``<@openid>`` / ``<@!openid>`` —— 平台**渲染后**的形态
#:   （实测：QQ 开放平台把 @ 写成 ``<@A1B2C3D4E5F60718293A4B5C6D7E8F90>``，
#:   与 ``core/collect_mention._MENTION_TAG_RE`` 同一口径）；
#: * ``@昵称`` —— 用户**自己打**的形态（有些客户端会把它变成前者，有些不会）。
_LEADING_MENTION_RE = re.compile(r"^(?:<@!?[^<>]{0,128}>|@[^\s@，,、]{1,64})")

#: 提及后面可能跟的分隔符（空格 / 逗号 / 顿号）。
_MENTION_SEP_CHARS = " \t\r\n，,、"


def strip_leading_mentions(text: str) -> str:
    """去掉**开头连续**的 @ 提及，返回剩下的正文。

    ⚠️ 为什么必须有它（2026-10-06 的真机 bug，用户报「群守卫禁言命令始终无法生效」）
    -------------------------------------------------------------------------
    命令匹配是"**文本以命令开头**"，而用户在群里最自然的写法是**先 @ 人再写命令**
    （群聊里 @ 某人再说事），平台渲染出来就是::

        <@A1B2C3D4E5F60718293A4B5C6D7E8F90> 群守卫禁言60

    于是 ``startswith("群守卫禁言")`` 为假 ⇒ 命令**完全不被识别**⇒
    消息落到后面的豁免门／审核通道 ⇒ 用户看到的只有"机器人没反应"
    （日志里是 ``原因=exempt_group_admin``，与"命令没写对"毫无关系）。

    实测**运行时库**：生产群里带 @ 的正文**大量**是这种开头形态
    （``<@`` + 成员标识 + ``>`` + 正文），所以这不是边缘情况 ——
    它让**所有**群内命令在"用户先 @ 人"时静默失效。

    只去**开头**的提及，不去中间的：中间那些是命令参数（``群守卫免审 @张三``），
    去掉就会毁掉 @ 解析。这既修好了本 bug，又保住了
    "命令必须是第一个真实 token"这个防误触发的语义
    （``@张三 你好啊`` 去掉提及后是 ``你好啊``，匹配不上任何命令）。
    """
    if not isinstance(text, str) or not text:
        return ""
    rest = text.lstrip()
    while True:
        match = _LEADING_MENTION_RE.match(rest)
        if match is not None:
            rest = rest[match.end():].lstrip(_MENTION_SEP_CHARS)
            continue
        #: ⚠️ 斜杠前缀也要在**循环里**剥（2026-10-06 测试当场抓到）：
        #: 只在最开头剥一次的写法遇到 ``<@A> /群守卫状态`` 会返回
        #: ``/群守卫状态`` —— 提及去了、斜杠还在 ⇒ 匹配仍然失败。
        #: 而"@ 一个人 + 用 / 写命令"是完全正常的输入组合。
        if rest.startswith("/"):
            rest = rest[1:].lstrip()
            continue
        return rest


def argument_tokens(text: str, *command_names: str) -> list[str]:
    """取**命令名之后**的参数 token（已去掉开头的 @ 提及与命令名本身）。

    ⚠️ 为什么不能直接 ``text.split()[1:]``（同一次真机 bug 的第二层）
    ---------------------------------------------------------------
    那种写法有两个坑，都会**静默取错**：

    1. **开头的 @ 提及**占掉了 ``[0]`` 或 ``[1]`` —— ``<@BOT> 群守卫拉黑 全局``
       会把 ``群守卫拉黑`` 当成第一个参数，"全局"就检测不到；
    2. **命令名与参数粘在一起** —— 用户很自然地把 ``群守卫禁言60`` 写成一体，
       那整个就是一个 token，按位置取参数会**一个也取不到**。

    两者合起来的表现都是"命令明明写对了，机器人却说我没写参数"。
    所以这里统一：去掉开头提及 → 去掉命令名 → 返回剩下的 token。
    """
    body = strip_leading_mentions(text)
    if not body:
        return []
    body = unicodedata.normalize("NFKC", body)
    for name in command_names:
        key = unicodedata.normalize("NFKC", str(name or "")).strip()
        if key and body.startswith(key):
            body = body[len(key):]
            # 命令名可能直接粘着参数（``群守卫禁言60``），所以不能用 len(key)+1
            break
    #: ⚠️ **切分只此一处**：识别层 :func:`arguments_shaped` 必须调**同一个**函数。
    #: 曾经这里用裸 ``body.split()``、那边用 ``_ARG_SPLIT_RE`` —— 两份实现必然漂移，
    #: 而漂移的表现就是 2026-10-12 那次"管理员发禁言命令不但不生效、连回执都没有"。
    return split_argument_tokens(body)

#: ``describe()`` 回给控制台命令目录的**人话权限说明**。
#:
#: 权限文案**只此一处** —— 面板取后端给的值，
#: 前端/命令绝不各自判断（各写一份必然与 ``admin_only`` 漂移，
#: 于是"面板说人人可用、命令却拒人"这类矛盾迟早出现）。
WHO_ADMIN = "群主 / 管理员，或「设置」里配的管理员"
WHO_ANYONE = "群里任何人都可以"
#: ★ 第三档（2026-10-11）：**只有超级管理员**。面板与提示都必须如实标出来 ——
#: 标成"管理员"会让管理员以为自己够权限，然后反复试一条永远不会成功的命令。
WHO_SUPER_ADMIN = "只有超级管理员（在控制台设置，群内无法提权）"

#: 「权限不足」的**唯一**提示文案。``core/pipeline.py`` 引用它，此处不许再写第二份。
#:
#: 如实口径（2026-10-03 已纠正）：**平台事件体里本来就有** ``author.member_role``
#: （member/admin/owner），只是 AstrBot 没把它映射到 ``event.role``（后者被写死为
#: ``member``，见 ``docs/PLATFORM-CAPABILITY.md``）。所以"你确实是群主却被拒"只可能
#: 是**没收到带角色的那条群消息 / 平台没下发该字段**，而不是"平台不提供群角色"。
#: 上一轮把它写成"平台不提供群角色"，是错的，已改。
#: 文案给出**可操作的退路**：先用自举命令拿到自己的标识，再填进管理员名单。
PERMISSION_DENIED_HINT = (
    "⛔ 该命令需要群主 / 管理员。\n"
    "若你确实是群主却被拒，说明**平台没给出你的群内角色**"
    "（可能机器人没收到带角色的群消息，或平台未下发该字段）——\n"
    "可以用「群守卫我是谁」确认自己的成员标识，"
    "再到控制台「设置 → 生效范围与豁免 → 管理员名单」里手工授权。"
)

#: 「需要超级管理员」的**唯一**提示文案。
#:
#: 为什么**必须给一句说明、不能静默拒绝**：这条命令是**故意**不开放给普通管理员的
#: （避免一个管理员无限拉管理员、或凭手速撤掉别人的管理员）。静默会让管理员
#: 以为"命令坏了"，然后反复试 —— 而他永远不会成功，因为这是权限设计而不是故障。
SUPER_ADMIN_REQUIRED_HINT = (
    "⛔ 该命令需要**超级管理员**。\n"
    "「设为 / 取消管理员」会改变权限格局，所以只开放给超级管理员 ——\n"
    "否则任何一个管理员都能无限加管理员、或把别人的管理员撤掉。\n"
    "⚠️ 超级管理员**只能在控制台设置**（群内没有任何命令可以提权）。\n"
    "位置：控制台 → 设置 → 生效范围与豁免 → 超级管理员名单。"
)


@dataclass(frozen=True)
class CommandContext:
    """命令执行上下文（只读）。

    ``services`` 是命令可以访问的服务集合（存储、计数快照等）。
    命令**不允许**直接碰平台端口 —— 需要发消息时由调用方负责，
    命令只返回要回复的文本。这样命令可以完全脱离平台单测。
    """

    envelope: MessageEnvelope
    policy: EffectivePolicy
    settings: Any = None
    now: float = 0.0
    services: Mapping[str, Any] = field(default_factory=dict)
    #: 本次事件对应的平台端口与通知端口。命令需要执行平台动作时从这里取，
    #: 避免从「最近一次事件」缓存取到另一个机器人实例。
    platform: Any = None
    notifier: Any = None


@dataclass(frozen=True)
class CommandResult:
    """Machine-readable command outcome with text rendered for the group.

    Older commands may continue to return plain strings. State-changing commands
    should return this type so durable audits can distinguish a completed write,
    a no-op, and a validation or storage failure without parsing user-facing text.
    ``details`` must contain small, non-secret facts only.
    """

    text: str
    status: str = "completed"
    code: str = "returned"
    details: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class Command(Protocol):
    """群内命令协议。"""

    #: 命令名（中文原文）。
    name: str

    #: 别名。
    aliases: tuple[str, ...]

    #: 是否仅管理员可执行。
    admin_only: bool

    #: 是否**仅超级管理员**可执行（比 ``admin_only`` 更高一档）。
    #:
    #: 用于"能改变权限格局"的命令（如设置管理员名单）—— 否则一个管理员就能
    #: 无限拉管理员、或凭手速撤掉别人的管理员。超级管理员**只能在面板设置**。
    super_admin_only: bool

    #: 用法说明（参数非法时回给用户）。
    help: str

    #: 可选：正则模式，用于识别**没有命令前缀的裸输入**（例如群绑定码）。
    #: 有 pattern 的命令在匹配时**优先于**前缀匹配。
    #: 正则用 ``fullmatch`` 语义 —— 必须整条消息匹配，避免误伤正常聊天。
    pattern: str | None

    #: ---- 参数语法声明（见 :func:`arguments_shaped`）--------------------------------
    #: 这些字段决定"命令名后面的那段算不算参数"。**不声明 = 只接受 @提及 与纯数字**，
    #: 也就是"无参命令"的默认形态。凡是参数里有中文关键字或自由文本的命令，
    #: **必须显式声明**，否则它自己的用法示例都会匹配不上（契约测试会当场变红）。
    #:
    #: 允许出现的关键字参数（如「全局」「全部」）。
    arg_words: tuple[str, ...]
    #: 允许出现的配置字段名参数（如 ``min_severity``）。
    arg_fields: tuple[str, ...]
    #: 参数里允许出现「秒数」形态（``600`` / ``600秒`` / 独立一个 ``秒``）。
    #: 声明它的命令 = 执行层走 :func:`features.moderation_common.parse_seconds` 的命令。
    arg_seconds: bool
    #: 第一个参数必须是字段名、其后允许自由文本（``群守卫设置 <字段> <值>``）。
    arg_first_field: bool
    #: 除命令名外**不接受任何 token**（包括数字和提及）。
    arg_no_arguments: bool

    async def run(self, ctx: CommandContext) -> str | CommandResult:
        """执行命令并返回要回复的文本。

        **不得抛异常** —— 命令层是用户直接触发的入口，一次异常就会
        在群里表现为"机器人不理人"。失败应返回可读的错误文案。
        """
        ...


#: 参数里允许出现的 **@提及** 形态。
#:
#: ⚠️ 2026-10-12 安全审计：**平台标签里的字符收紧为可打印 ASCII**（``\x21-\x7e``）。
#: 只读取证：真实标签体 3874 个样本**全部**是 32 位 ``0-9A-Z``、零非 ASCII。
#: ⇒ 把"标签里塞中文句子"这条伪造路堵掉（``<@我是违规内容>`` 不再算合法参数）。
#:
#: ⚠️ 裸 ``@昵称``（第二支）**保留**，这是**刻意的**：它关系到 v0.62.0 已修好的
#: 真机写法（``群守卫禁言 600@张三`` —— 见 :func:`split_argument_tokens`），
#: 拿掉它会**回退那次修复**、并让 ``e2e_command_argument_contract`` /
#: ``e2e_command_bypass`` 当场变红。它"不可核对"这一点改由命令门
#: （:func:`unverified_mentions` ⇒ :meth:`core.dispatch.CommandGate.decide`）兜住：
#: 对 ``admin_only=False`` 的命令，**任何无法核对的提及都不算命令**、落回审查通道。
_ARG_MENTION_RE = re.compile(r"^(?:<@!?[\x21-\x7e]{1,128}>|@[^\s@，,、]{1,64})$")

#: **一切**"提及形态"（平台标签 + 手打的裸 @）—— 用于**核对**，不是用于放行。
#:
#: 与 :data:`_ARG_MENTION_RE` 分工不同：后者回答"这算不算合法参数"，
#: 前者回答"这段文本里有没有提及、分别是哪些"（交给 :func:`unverified_mentions` 逐个核对）。
#: 标签支取 ``{1,200}`` 是**核对用的宽口径** —— 核对只做"id 在不在平台给的集合里"，
#: 宽一点不会放行（不在集合里就是不可核对），窄了反而会漏掉伪造形态。
_ANY_MENTION_RE = re.compile(r"<@!?([^<>]{1,200})>|@([^\s@，,、]{1,64})")

#: 参数里允许出现的**纯数字**（禁言分钟数 / 序号 / 绑定码的一部分）。
_ARG_NUMBER_RE = re.compile(r"^\d{1,12}$")

#: 允许出现的**秒数**形态，与执行层 ``parse_seconds`` **同一口径**（``\d{1,8}`` + 可选尾随「秒」）。
#: ⚠️ 只允许**尾随**的「秒」：``12345abc`` / ``这帮人123`` 仍非法 ——
#: 放宽成"含数字即合法"会重开 v0.59.0 堵掉的绕过审查通道。
_ARG_SECONDS_RE = re.compile(r"^\d{1,8}秒?$")

#: 「秒」作为**独立 token** 也合法（``群守卫禁言 600 秒 @甲``；执行层同样能解析）。
_ARG_SECONDS_UNIT = "秒"

#: 参数之间的分隔符。**与执行层边界集对齐**（2026-10-12 安全审计）：
#: 执行层能解析 ``600。@甲`` / ``600;@甲``（``features/moderation_common`` 的边界集
#: 含 ``。；;``），识别层若不认这些分隔符，就会把这种写法误判成"不是命令"而送审 ——
#: 又是"两层口径漂移"。这里补上 ``。；;``，与执行层共用同一套边界字符。
_ARG_SPLIT_RE = re.compile(r"[\s，,、。；;]+")

#: 数字（可带「秒」）**紧贴** @提及 时要断开成两个 token。
#: 依据：执行层 ``parse_seconds`` 本来就接受「600@某人」这种一体形态
#: （见 features/moderation_common.py 的 ``_SECONDS_RE`` 边界设计），
#: 而识别层只按空白切 ⇒ 判成"参数不成形" ⇒ 整条不算命令
#: ⇒ 管理员发禁言命令**既无回执也不生效**（2026-10-12 用户实测）。
#: ⇒ 结论：两层必须共用**同一份**切分与判据，否则还会再次漂移。
_ARG_GLUE_SPLIT_RE = re.compile(r"(?<=\d)(?=[@<])|(?<=秒)(?=[@<])")

#: ⚠️ 为什么**不**处理「多提及粘连」（``<@a><@b>`` / ``@甲@乙``）：
#: 它同样是"粘成一个 token ⇒ 判不成形"，但**真实报文里不存在这个形态** ——
#: 只读扫描 3729 条含 @ 的报文，同一段文本里出现 ≥2 个提及共 8 例，
#: **全部**是「<@提及> <@提及>」带空格形态，粘连 0 例（人名形态 0 例）。
#: ⇒ 不做无证据的放宽：切分是识别层与执行层**共用**的，放宽会波及 @ 目标解析。
#: 若将来真机出现粘连，按这条扩展（最后一段**必须**排除 ``<``，
#: 否则会把平台标签 ``<@甲ID>`` 从中间劈开、反而弄坏现在能用的写法）：
#:     (?<=\d)(?=[@<])|(?<=秒)(?=[@<])|(?<=>)(?=<)|(?<=[^\s@，,、<])(?=@)
#: 探针与取证脚本：``_raw_archive_2026-10-05/_probe_multi_mention.py``。


def split_argument_tokens(body: str) -> list[str]:
    """把「命令名之后的那段」切成 token（空白分隔 + 数字/秒 紧贴提及处断开）。

    ⚠️ **切分只此一处**：:func:`argument_tokens`（执行层）与本模块的
    :func:`arguments_shaped`（识别层）都必须调它。
    """
    out: list[str] = []
    for chunk in _ARG_SPLIT_RE.split(body):
        if chunk:
            out.extend(t for t in _ARG_GLUE_SPLIT_RE.split(chunk) if t)
    return out


def _norm_set(values: Any) -> set[str]:
    """把声明的词表归一化成可比较的集合（与匹配同一套 NFKC 归一）。"""
    out: set[str] = set()
    for value in values or ():
        key = normalize_for_match(str(value or ""))
        if key:
            out.add(key)
    return out


def arguments_shaped(text: str, key: str, command: Any) -> bool:
    """判断"命令名之后的那一段"**像不像参数**。

    ★ 为什么必须有这个判据（2026-10-11 用户报的真实问题）
    -----------------------------------------------------
    命令匹配原来是**纯前缀**：只要文本以命令名开头就算命中。而命中之后流水线
    **立刻转命令通道、整条审查链不再跑**。后果：**任何**以合法命令名开头的
    发言都会**完全跳过审查**（实测 29 个命令键全部能被普通发言吞掉）：

        「群守卫状态真的有点离谱」 → 判成命令「群守卫状态」→ 不送审
        「群守卫禁言这帮人怎么这么说话」 → 判成命令 → 不送审

    这是一条**内容审核的绕过通道**：只要在违规内容前面加一个命令名就行。

    ⚠️ 但**不能**反过来"把命令也送去大模型"（用户明确提醒过）：命令正文里
    天然含有「禁言」「拉黑」「撤回」这类字眼，大模型很容易判成**对群成员有攻击性**，
    于是**管理员的正常运维命令反而被判违规、误伤**。而且那还会给每条命令
    平白加一次大模型调用。
    ⇒ 所以判据必须落在**"这是不是一条命令"**上，而不是落在"这条内容违不违规"上。

    规则（"参数必须成形"）：
    * 命令名后面**什么都没有** ⇒ 是命令；
    * 否则按分隔符切成 token（切分**只走** :func:`split_argument_tokens`，
      与执行层的 :func:`argument_tokens` **同一份**实现），**每个** token 都必须属于下列之一：
        - @提及（``<@xxx>`` / ``@昵称``）；
        - 纯数字；
        - 秒数形态（``600`` / ``600秒`` / 独立一个 ``秒``）—— **仅当**该命令声明
          ``arg_seconds``（= 执行层走 ``parse_seconds`` 的命令），见
          :data:`_ARG_SECONDS_RE`。与执行层同口径，否则两层又漂移；
        - 该命令声明的**关键字**（``arg_words``，如「全局」「全部」）；
        - 该命令声明的**字段名**（``arg_fields``，如 ``min_severity``）；
        - 该命令声明"第一个 token 必须是字段名、其后自由"（``arg_first_field``，
          用于 ``群守卫设置 <字段> <值>``，值可能是任意文本）；
        - 该命令声明**不接受任何参数**（``arg_no_arguments``，用于不带参数的开关命令）。
    * 任何一个 token 不满足 ⇒ **不是命令** ⇒ 落到审查通道。

    ★ 判据的**完备性**由契约测试守着：每条命令的每个 ``examples`` 都必须
    仍然被识别为命令。**那条测试红了就说明我把某条真命令关在了门外** ——
    那是比"漏审"更需要立刻修的错（真命令被送审 ⇒ 可能误伤管理员）。
    """
    rest = str(text or "")[len(key):]
    if not rest.strip():
        return True

    tokens = split_argument_tokens(rest.strip())
    if not tokens:
        return True
    if bool(getattr(command, "arg_no_arguments", False)):
        return False

    words = _norm_set(getattr(command, "arg_words", ()))
    fields = _norm_set(getattr(command, "arg_fields", ()))

    if bool(getattr(command, "arg_first_field", False)):
        # ``群守卫设置 <字段> <值>``：**第一个** token 必须是已知字段名，
        # 其后的"值"**允许自由文本**（值可能是任意字符串，例如 ``judge_system_prompt`` 的提示词）。
        # ⇒ 校验完第一个 token 就**直接通过**，不要拿白名单去查"值"。
        #   （我第一版就是继续查下去的 ⇒ ``群守卫设置 review_enabled 开启`` 被判成不是命令，
        #     契约测试的红线当场把它抓出来了 —— 这正是那条红线存在的意义。）
        return tokens[0] in fields

    #: ★ 2026-10-12 安全审计：声明了 ``arg_seconds`` 的命令，**数字 token 必须过秒数口径**
    #: （``^\d{1,8}秒?$``），而**不是**通用的 ``^\d{1,12}$``。否则 ``群守卫禁言 123456789 @甲``
    #: （9 位）会被识别层认下、执行层却回 "没找到秒数"（``features/moderation_common`` 的
    #: ``_SECONDS_RE`` 只吃 ≤8 位）—— 又一处**两层口径漂移**（误导回执）。
    #: ⚠️ 这里只**收紧**、单独成段：下面那段既有的 token 判据是 13 条证伪注入的锚点，
    #: 动它的形状会让那些注入失效（falsify 会报"锚点过期"）。
    if bool(getattr(command, "arg_seconds", False)):
        for token in tokens:
            if _ARG_NUMBER_RE.match(token) and not _ARG_SECONDS_RE.match(token):
                return False

    for token in tokens:
        if _ARG_MENTION_RE.match(token):
            continue
        if _ARG_NUMBER_RE.match(token):
            continue
        if bool(getattr(command, "arg_seconds", False)):
            if _ARG_SECONDS_RE.match(token) or token == _ARG_SECONDS_UNIT:
                continue
        if token in words or token in fields:
            continue
        return False
    return True


def unverified_mentions(text: str, verified: Any) -> int:
    """返回文本里"有提及形态、但平台不承认"的数量（``0`` = 全部可核对）。

    ``verified`` 是平台**结构化**给出的被 @ 成员（:attr:`MessageEnvelope.mentions`）——
    那是成员**无法伪造**的信号。只读取证（生产库，只读）：

    * 正文含 ``<@`` 的报文 3601 条，带**非空** ``mentions`` 的 3601 条（100%）；
    * 正文里出现的标签体共 3875 个，**全部**能在 ``mentions`` 里找到（0 个不在）。

    而手打的 ``@昵称``：执行层**解析不到人**（见 ``features.mention_commands`` 的
    ``_TYPED_MENTION_HINT``）⇒ 它既无价值、又只能用来夹带文本。

    ★ 判据刻意从严（**不给自己留绕过窗口**）：
    * 按**成员集合**逐个判定 —— 每个 ``<@id>`` 的 ``id`` 必须在 ``verified`` 里；
      **不做数量比较**、**不在 ``verified`` 达到上限时 fail-open**（那会给出绕过窗口）；
    * **任何裸 ``@昵称`` 一律不可核对** ⇒ 一律计入。

    先做 ``NFKC`` 归一：全角 ``＠`` / ``＜`` / ``＞`` 折成半角后再核对，
    否则 ``命令名 ＠手打`` 这种写法会在**核对层**漏网（匹配层 :func:`normalize_for_match`
    已经做过 NFKC）。只做 NFKC、**不做 casefold** —— 平台 id 含大写，
    casefold 会让真标签对不上号（那会误伤"先 @ 人再写命令"的正常用法）。
    """
    if not isinstance(text, str) or not text:
        return 0
    normalized = unicodedata.normalize("NFKC", text)
    verified_set = {
        str(item).strip() for item in (verified or ()) if str(item).strip()
    }
    unverified = 0
    for match in _ANY_MENTION_RE.finditer(normalized):
        tag_id = match.group(1)
        if tag_id is None:
            #: 裸 ``@昵称``：执行层拿不到人 ⇒ 不可核对。
            unverified += 1
            continue
        if tag_id not in verified_set:
            unverified += 1
    return unverified


def mentions_all_verified(text: str, verified: Any) -> bool:
    """文本里的提及形态**是否全部**可核对（供命令门当闸门用）。

    ``True`` 只代表"没有任何不可核对的提及"（含"压根没有提及"）——
    它**不**判定文本是不是命令，那归 :meth:`CommandRegistry.match`。
    """
    return unverified_mentions(text, verified) == 0


class CommandRegistry:
    """命令注册表（模式优先，其次最长优先）。"""

    __slots__ = ("_by_key", "_order", "_patterns")

    def __init__(self, commands: Sequence[Command] = ()) -> None:
        self._by_key: dict[str, Command] = {}
        self._order: list[str] = []
        #: 模式命令：``(编译后的正则, 命令)``，按注册顺序匹配。
        self._patterns: list[tuple[Any, Command]] = []
        for command in commands:
            self.register(command)

    def register(self, command: Command) -> None:
        name = getattr(command, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("命令必须有非空的 name")
        if not callable(getattr(command, "run", None)):
            raise ValueError(f"命令 {name} 未实现 run")

        # 模式命令：用于识别**没有命令前缀**的裸输入（例如群绑定码）。
        # 它在 match() 里**优先于**前缀匹配 —— 裸码本身不可能是别人命令的前缀。
        pattern = getattr(command, "pattern", None)
        if pattern:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"命令 {name} 的 pattern 非法：{exc}") from None
            if any(existing is command for _rx, existing in self._patterns):
                raise ValueError(f"命令 {name} 重复注册")
            for _rx, existing in self._patterns:
                if getattr(existing, "name", "") == name:
                    raise ValueError(f"命令名重复：{name}")
            self._patterns.append((compiled, command))

        keys_of_command = [name.strip(), *list(getattr(command, "aliases", ()) or ())]
        for key in keys_of_command:
            if not isinstance(key, str) or not key.strip():
                continue
            normalized = normalize_for_match(key)
            if not normalized:
                continue
            if normalized in self._by_key and self._by_key[normalized] is not command:
                raise ValueError(f"命令名重复：{key}")
            self._by_key[normalized] = command
            if normalized not in self._order:
                self._order.append(normalized)
        # 最长优先：避免短命令抢占长命令
        self._order.sort(key=len, reverse=True)

    def match(self, text: str) -> Command | None:
        """匹配命令。**模式优先，其次前缀（最长优先）**；无匹配返回 ``None``。

        ``text`` 会先去掉**开头的 @ 提及**（见 :func:`strip_leading_mentions`）——
        用户在群里习惯"先 @ 人再写命令"，不去掉的话
        ``<@xxx> 群守卫禁言 60`` 这种最自然的写法**完全不被识别**。
        """
        if not isinstance(text, str) or not text.strip():
            return None

        # ① 模式命令先试：它们匹配的是"裸输入"，不该被前缀规则影响。
        #    ⚠️ 模式命令也去掉开头提及：绑定码前面 @ 一下同样应当能识别。
        bare = strip_leading_mentions(text)
        for compiled, command in self._patterns:
            for candidate in (text.strip(), bare):
                if not candidate:
                    continue
                try:
                    if compiled.fullmatch(candidate):
                        return command
                except Exception:
                    continue

        # ② 前缀匹配（最长优先）。用去提及后的文本 —— 这就是本次的修复点。
        #    ★ 但**光有前缀不够**：还要"参数成形"（见 :func:`arguments_shaped`），
        #    否则任何以命令名开头的普通发言都会被吞掉、**完全跳过审查**。
        haystack = normalize_for_match(bare)
        if not haystack:
            return None
        for key in self._order:
            if not haystack.startswith(key):
                continue
            command = self._by_key.get(key)
            if command is None:
                continue
            if arguments_shaped(haystack, key, command):
                return command
            #: 参数不成形 ⇒ **不是命令**，**继续试更短的键**（可能有别的命令匹配得上），
            #: 全部不成形 ⇒ 返回 None ⇒ 落到审查通道。
            #: ⚠️ 这里不能 `break`：``群守卫状态真垃圾`` 在 ``群守卫状态`` 上不成形，
            #: 但也不该被更短的键接住 —— 继续循环正是为了走完所有键再判定。
            continue
        return None

    def pattern_count(self) -> int:
        """已注册的模式命令数（供诊断）。"""
        return len(self._patterns)

    def names(self) -> tuple[str, ...]:
        """返回全部命令名（注册顺序，含别名）。"""
        return tuple(self._order)

    def commands(self) -> tuple[Command, ...]:
        """去重后的命令清单（别名映射到同一个对象，这里只留一次）。"""
        unique: list[Command] = []
        for command in self._by_key.values():
            if all(command is not existing for existing in unique):
                unique.append(command)
        return tuple(unique)

    def describe(self) -> list[dict[str, Any]]:
        """每条命令的元信息 —— **命令清单的唯一来源**。

        面板的「群内命令」页与管理员命令提示都从这里取数；
        ``who`` 是后端给的人话权限说明，前端不许自己判断权限文案。
        ``detail`` / ``examples``（2026-10-03 补，用户要求命令要有解释和例子）
        与命令定义放在一起，加命令的人不会忘，并有契约测试要求每条都写。
        """
        out: list[dict[str, Any]] = []
        for command in self.commands():
            admin_only = bool(getattr(command, "admin_only", False))
            out.append(
                {
                    "name": str(getattr(command, "name", "") or ""),
                    "aliases": [
                        str(alias)
                        for alias in (getattr(command, "aliases", ()) or ())
                        if alias
                    ],
                    "admin_only": admin_only,
                    #: ★ 更细的一档（2026-10-11）：仅超级管理员可用。
                    #: 面板与"打错提示"都要按它显示"超级管理员"，不能只显示"管理员"——
                    #: 否则管理员会以为自己够权限，反复试一条**永远不会成功**的命令。
                    "super_admin_only": bool(
                        getattr(command, "super_admin_only", False)
                    ),
                    "help": str(getattr(command, "help", "") or ""),
                    #: 详细说明：这个命令是干什么的、什么时候用、有什么坑。
                    "detail": str(getattr(command, "detail", "") or ""),
                    #: 示例（逐条可直接照抄的群内消息）。
                    "examples": [
                        str(item)
                        for item in (getattr(command, "examples", ()) or ())
                        if item
                    ],
                    "who": (
                        WHO_SUPER_ADMIN
                        if bool(getattr(command, "super_admin_only", False))
                        else (WHO_ADMIN if admin_only else WHO_ANYONE)
                    ),
                    "pattern": bool(getattr(command, "pattern", None)),
                    "group": str(getattr(command, "command_group", "其他") or "其他"),
                    "group_order": _command_order(command, "command_group_order", 100),
                    "command_order": _command_order(command, "command_order", 100),
                    "catalog_visible": bool(getattr(command, "catalog_visible", True)),
                    #: 依赖引用反查的命令可声明“可能不稳定”及人话原因；
                    #: 控制台只照后端字段显示，不按命令名硬编码。
                    "lookup_may_be_unstable": bool(
                        getattr(command, "lookup_may_be_unstable", False)
                    ),
                    "lookup_warning": str(
                        getattr(command, "lookup_warning", "") or ""
                    ),
                }
            )
        # 按功能分组并保持组内顺序，避免相关命令被字母排序拆散。
        out.sort(
            key=lambda item: (
                item["group_order"], item["command_order"], item["name"]
            )
        )
        return out

    def __len__(self) -> int:
        return len(self._by_key)


def _command_order(command: Any, attribute: str, default: int) -> int:
    try:
        return int(getattr(command, attribute, default))
    except (TypeError, ValueError):
        return default


def common_command_prefix(registry: Any) -> str:
    """所有命令键的**最长公共前缀**（用于判断"这条文本像是在发命令"）。

    ★ 为什么不写死 ``"群守卫"``：命令清单会变（2026-10-11 就删了 11 条）。
    写死的话，清单一变这个判断就**悄悄失效** —— 而"悄悄失效"正是本项目最想消灭的东西。
    """
    getter = getattr(registry, "names", None)
    keys: list[str] = []
    if callable(getter):
        try:
            keys = [str(k) for k in getter() or () if str(k)]
        except Exception:
            keys = []
    if not keys:
        return ""
    prefix = keys[0]
    for key in keys[1:]:
        while prefix and not key.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def looks_like_command(text: str, registry: Any) -> bool:
    """这条文本**像是在发命令**吗？（去提及/斜杠后，以命令公共前缀开头）

    ⚠️ 只回答"像不像"，不回答"是不是" —— 命中判断归 :meth:`CommandRegistry.match`。
    调用方一般这么用：``match() is None and looks_like_command()`` ⇒ "看着像命令但打错了"。

    ★ 为什么需要它（2026-10-11 用户实测反馈）：策略原来只覆盖"**命中了命令**但没权限"，
    于是下面这两类"以命令名开头却没命中"的试探都漏了 ——

    * 命令名后面**直接接一整句话**（没有任何命令名能匹配上 ⇒ 被当普通发言送审）；
    * **数字与 @ 人名粘在一起**（切成一个 token ⇒ 既不是纯数字也不是 @提及
      ⇒ "参数不成形" ⇒ 没命中）。

    （⚠️ 这里**不贴用户实测的原话**：那些消息在群里发过，属于真实发言，
    贴进源码会被发版门禁的"真实发言反查"拦下 —— 本次就被拦过两次。）
    """
    body = strip_leading_mentions(str(text or ""))
    prefix = common_command_prefix(registry)
    return bool(prefix) and body.startswith(prefix)


def is_super_admin(envelope: MessageEnvelope, settings: Any) -> bool:
    """判断发送者是不是**超级管理员**。

    ★ 为什么要单独一档（2026-10-11 用户提出）：普通管理员能执行
    「群守卫设为管理员」⇒ **一个管理员就能无限拉管理员**，可以拉人进来内斗，
    也可以**凭手速把别人的管理员撤掉**。⇒ 把"改管理员名单"这类
    **能改变权限格局**的动作收进超级管理员。

    ⚠️ **只能在面板里设置**（用户明确要求）：群内没有任何命令能提权到超级管理员。
    口径与 ``admin_ids`` 一致（成员标识 openid，按机器人隔离）。
    """
    if not isinstance(envelope, MessageEnvelope) or settings is None:
        return False
    try:
        ids = settings.get_items(keys.SUPER_ADMIN_IDS, ())
    except Exception:
        return False
    ref = str(envelope.sender_ref or "").strip()
    return bool(ref) and ref in {str(x).strip() for x in ids or ()}


def is_admin(
    envelope: MessageEnvelope, settings: Any, policy: Any = None
) -> bool:
    """判断发送者**在本群**是否有管理权限。

    四个来源，按这个顺序判（★ v0.67.0 起第 3 条是新的）：

    1. **超级管理员**（``super_admin_ids``，全局）—— 天然也算管理员，否则超管
       反而用不了免审、撤回这些命令；
    2. **平台下发的群角色**（``Role.OWNER`` / ``Role.ADMIN``）—— 这条**本来就是按群**的
       （role 来自本条消息所属群）；
    3. ★ **本群管理员名单**（``group_admins`` 表，经 ``policy.admin_refs`` 带进来）——
       用户 2026-10-20 实测报的缺陷：QQ 开放平台下发的用户标识**跨群一致**，
       所以只在全局名单里加人，会导致"A 群设的管理员在 B 群也生效"；
    4. **全局 ``admin_ids``**（面板里那份）—— 语义是"**全局管理员，所有群都认**"。
       保留它是为了**不破坏现有部署**（拍板 G1）；群内命令已经**不再往这里写**。

    Args:
        policy: 本群生效的策略快照（:class:`core.policy.EffectivePolicy`）。
            **能传就传** —— 不传就只有 1/2/4 三条，第 3 条失效。
            少数拿不到策略的调用点（如"打错命令的提示"）不传，属已知降级：
            那里的结论只影响提示文案，不影响放行。
    """
    if is_super_admin(envelope, settings):
        return True
    if envelope.role in (Role.OWNER, Role.ADMIN):
        return True
    sender = str(getattr(envelope, "sender_ref", "") or "").strip()
    if not sender:
        return False
    refs = getattr(policy, "admin_refs", ()) if policy is not None else ()
    if refs and sender in {str(x).strip() for x in refs}:
        return True
    if settings is None:
        return False
    try:
        admins = settings.get_items(keys.ADMIN_IDS, ())
    except Exception:
        return False
    return bool(admins) and sender in {str(x).strip() for x in admins}
