"""零信任入站校验器 —— 所有不可信数据的**唯一**入口。

为什么要有这一层
----------------
平台适配层从 AstrBot 事件对象上取到的字段，类型与内容**完全不可信**：
可能是 ``None``、可能是超长字符串、可能夹带控制字符或零宽字符（用于绕过关键词
过滤）、可能是孤立代理项（一编码就炸）、可能整条消息链是空的。

因此本模块承担三件事：

1. **结构校验**：必填字段缺失 / 类型不符 → 结构化拒绝，而不是让异常穿到事件处理器。
2. **内容净化**：剥离控制字符与不可见字符、修掉孤立代理项、截断超长内容。
3. **语义归一**：角色字符串归一成枚举，时间戳兜底到合理区间。

**关键不变量**：本模块只会抛出 :class:`core.errors.ValidationFailed`（这是预期内的
控制流，代表"这条消息不该被处理"），绝不抛出其它异常。
"""

from __future__ import annotations

import math
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

from . import review_defaults as defaults
from .errors import ValidationFailed
from .log import get_logger
from .models import (
    MessageEnvelope,
    RawInbound,
    ROLE_SOURCE_GROUP_MESSAGE,
    ROLE_SOURCE_QQ_GROUP_MESSAGE,
    Role,
)

_log = get_logger()

# ---------------------------------------------------------------------------
# 上限
# ---------------------------------------------------------------------------

#: ``message_id`` 的长度上限（**默认值**，可被配置覆盖）。
#:
#: ## 为什么是 256，而不是"够用就行"的 128（2026-10-09 真事故）
#:
#: ``message_id`` 是平台下发的**不透明令牌**（``ROBOT1.0_…``），不是文本。
#: 实测它的结构是「``ROBOT1.0_`` + 头部 + 唯一中段 + **约 22 位固定尾部**」——
#: 以 137 长度的样本为例，**2067/2936 共享同样的 16 位尾部**，
#: 也就是说**尾部是令牌的一部分**，不是可以随便丢的填充。
#:
#: 原先默认 128 < 真实长度 **137** ⇒ :func:`sanitize_text` 把尾巴**静默砍掉 9 位**
#: ⇒ 撤回时把残缺令牌发给平台 ⇒ ``40061001 请求参数无效``。
#: 全库 **2915 行**因此撤不掉（控制台手动 / 群内命令 / **违规自动撤回** 三条路全废），
#: 而面板只说"撤回失败"—— 从现象完全看不出"是令牌被自己截断了"。
#:
#: ⇒ 两条结论：
#:
#: 1. **令牌不许走"文本截断"**：文本砍短人还能读，令牌砍短就作废；
#: 2. **上限不能卡在实测边界**：实测最长 137，就别设 137（更别设 128），留足余量取 256。
#:
#: ⚠️ 内部设置 schema 里同一项（``limits_max_message_id_chars``）的 ``default``
#: **必须与这里一致** —— 同一个上限有两个源，正是"配置看着生效、实际没有"的经典成因。
#: 本模块的常量化 + 测试里的同源断言就是防它的。
_ID_MAX_DEFAULT = 256

#: 已经就 ``message_id`` 截断告过警的上限值 —— **同一个上限只喊一次**。
#:
#: 为什么必须防刷屏：上限一旦配小，**每条消息**都会被截；
#: 一条一条 WARNING 会迅速把 20MB 的日志刷掉、把别的现场挤走 ——
#: 而"告警刷屏"的最终下场就是没人再看它（本项目第 17 条教训的同一形态）。
#: 用户**改了上限值**会再提醒一次（那时属于新情况）。
_LOGGED_ID_CLIP: set[int] = set()


def _warn_id_clipped(limit: int, original: Any, cleaned: str) -> None:
    """``message_id`` 被上限截断时的**可见信号**（同一上限只喊一次）。

    "凡截断必须有信号"是本项目的硬纪律：没有这个信号，
    "令牌被自己砍掉尾巴"就只能表现为面板上一句无从解释的「撤回失败」。
    """
    if limit in _LOGGED_ID_CLIP:
        return
    _LOGGED_ID_CLIP.add(limit)
    _log.warning(
        "[N-Guard] message_id 被上限截断（原 %d → %d 字符）：**平台令牌截断即作废**，"
        "拿它撤回 / 被动回复都会被平台拒绝（表现为「请求参数无效 40061001」）。"
        "请把「运行参数与安全上限 → 字段上限 → 消息 ID 长度上限」调大到 %d（当前 %d 太小；"
        "实测真实长度只有 117 与 137 两种）。",
        len(str(original or "")), len(cleaned), _ID_MAX_DEFAULT, limit,
    )


@dataclass(frozen=True)
class Limits:
    """入站字段的长度上限。全部来自配置，代码里只有兜底默认值。"""

    max_text_chars: int = defaults.TEXT_CHARS
    max_ref_chars: int = 128
    max_name_chars: int = 64
    #: ⚠️ 不透明令牌（见 :data:`_ID_MAX_DEFAULT`）。**不是文本**。
    max_message_id_chars: int = _ID_MAX_DEFAULT

    #: 采集侧上限：附件条数 / 卡片字段数 / 引用片段数 / 嵌套深度。
    #: 这四项是**拒绝服务防线**：``msg_elements`` 是递归结构，
    #: 不限深不限条数的话，一条恶意构造的消息就能把处理耗时拉爆。
    max_attachments: int = defaults.ATTACHMENTS
    max_card_fields: int = defaults.CARD_FIELDS
    max_quoted: int = defaults.QUOTED_ITEMS
    max_nest_depth: int = 5

    #: 单条消息最多采纳多少个「被 @ 成员」。
    #: 群内授权命令（免审 / 取消免审）一次能点几个人由它决定；
    #: **超出部分会被丢掉**，命令会如实报告丢掉了几个（禁止静默）。
    max_mention_ids: int = 10

    @classmethod
    def from_settings(cls, settings: Any) -> "Limits":
        """从配置构造。任何取值异常都回退默认值（由 Settings 保证）。"""
        if settings is None:
            return cls()
        from . import keys

        return cls(
            max_text_chars=settings.get_int(
                keys.ADV_LIMITS_MAX_TEXT_CHARS, defaults.TEXT_CHARS, minimum=64),
            max_ref_chars=settings.get_int(
                keys.ADV_LIMITS_MAX_REF_CHARS, 128, minimum=8),
            max_name_chars=settings.get_int(
                keys.ADV_LIMITS_MAX_NAME_CHARS, 64, minimum=4),
            max_message_id_chars=settings.get_int(
                keys.ADV_LIMITS_MAX_MESSAGE_ID_CHARS, _ID_MAX_DEFAULT,
                minimum=8),
            max_attachments=settings.get_int(
                keys.ADV_LIMITS_MAX_ATTACHMENTS, defaults.ATTACHMENTS, minimum=1),
            max_card_fields=settings.get_int(
                keys.ADV_LIMITS_MAX_CARD_FIELDS, defaults.CARD_FIELDS, minimum=1),
            max_quoted=settings.get_int(
                keys.ADV_LIMITS_MAX_QUOTED, defaults.QUOTED_ITEMS, minimum=0),
            max_nest_depth=settings.get_int(
                keys.ADV_LIMITS_MAX_NEST_DEPTH, 5, minimum=0),
            # v0.67.3：不再有第二处硬顶 —— 原先 core/collect_mention 里另有一个
            # `_MAX_IDS_CEILING = 100`，配到 200 会**静默**被钳回 100
            # （配置看着生效、实际没有）。两处口径现在归一：上限只由配置决定。
            max_mention_ids=settings.get_int(
                keys.ADV_LIMITS_MAX_MENTION_IDS, 10, minimum=1),
        )


# ---------------------------------------------------------------------------
# 字符净化（已拆到 core/sanitize.py）
# ---------------------------------------------------------------------------

# 逐字符过滤 + 长度截断按「逻辑膨胀要拆文件」搬到 core/sanitize.py；
# 这里**再导出**（``infra/storage_binding_platform.py`` 等从本模块导入 ``sanitize_text``）。
from .sanitize import (  # noqa: F401,E402
    sanitize_avatar_url,
    sanitize_text,
    sanitize_text_ex,
    strip_unsafe,
)


def normalize_for_match(text: str) -> str:
    """把文本归一成适合做匹配的形态。

    用于关键词 / 正则规则的比对：全角折半角（NFKC）、大小写折叠、空白折叠。
    **只用于匹配**，绝不替换 ``MessageEnvelope.text`` —— 因为通知与日志里
    需要展示用户实际发的内容。
    """
    if not isinstance(text, str) or not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = normalized.casefold()
    return " ".join(normalized.split())


def has_cjk(text: str) -> bool:
    """文本是否含中日韩表意文字。"""
    if not isinstance(text, str):
        return False
    for char in text:
        code = ord(char)
        if (
            0x4E00 <= code <= 0x9FFF      # CJK 统一表意
            or 0x3400 <= code <= 0x4DBF   # 扩展 A
            or 0xF900 <= code <= 0xFAFF   # 兼容表意
            or 0x3040 <= code <= 0x30FF   # 日文假名
            or 0xAC00 <= code <= 0xD7AF   # 韩文音节
        ):
            return True
    return False


def contains_needle(haystack: str, needle: str) -> bool:
    """判断归一化文本 ``haystack`` 是否包含 ``needle``。

    除直接比对，还比对**去掉全部空白**的变体 —— 用来挡住
    「词中间插空格」这种最朴素的绕过：``广 告`` 原本可以绕过 ``广告``。

    该变体**只在 needle 含 CJK 时启用**：把 ``ab cd`` 折叠成 ``abcd``
    去匹配英文词 ``abcd`` 会造成误报，而"中文词内插空格"才是真实绕过手法。
    """
    if not isinstance(haystack, str) or not isinstance(needle, str):
        return False
    if not haystack or not needle:
        return False
    if needle in haystack:
        return True
    if not has_cjk(needle):
        return False
    return needle in "".join(haystack.split())


# ---------------------------------------------------------------------------
# 角色归一
# ---------------------------------------------------------------------------

#: 平台角色字面量 → :class:`Role`。
#:
#: ★ v0.68.0（用户拍板方案 B）：**只收平台的角色字面量，不收中文日常词**。
#: 原先这里还有 `"群主"` / `"管理员"` / `"成员"` / `"普通成员"` 四行，是"兼容某些平台
#: 把角色写成中文"的善意，但代价是**把日常词变成了权限开关**：
#: 实测把昵称塞进 `event.role` 的位置（`event.role="群主"`）会被认成 ``Role.OWNER``
#: ⇒ ``is_admin=True``。虽然 QQ 官方适配器把 `event.role` 写死为 ``member``、
#: OneBot 给的是英文，**没有任何已知来源会传中文**，但这属于"信任边界之外的文本 → 提权"，
#: 白名单不该比必要范围宽。
#:
#: 中文角色的**唯一合法入口**是 ``adapters/qq_role.py`` 的 ``author.member_role``，
#: 而那条通道只认 ``member`` / ``admin`` / ``owner`` 三个英文 token（其余一律拒 + 留痕）。
#: ⇒ 需要中文展示时请用 `Role` → 中文的**展示映射**（`features/groupmeta_feature.py` 等），
#: **不要**往这张表里加中文。
_ROLE_TABLE = {
    "owner": Role.OWNER,
    "creator": Role.OWNER,
    "admin": Role.ADMIN,
    "administrator": Role.ADMIN,
    "member": Role.MEMBER,
    "normal": Role.MEMBER,
}


def normalize_role(value: Any) -> Role:
    """把平台给的**角色字面量**归一成 :class:`Role`。

    只认 :data:`_ROLE_TABLE` 里的英文 token（大小写不敏感、首尾空白忽略）。
    其余一律 ``Role.UNKNOWN`` —— **不猜**，尤其是昵称/群名片这类用户可控文本
    绝不能被当成角色（见 `_ROLE_TABLE` 上方那段）。
    """
    if isinstance(value, Role):
        return value
    if not isinstance(value, str):
        return Role.UNKNOWN
    return _ROLE_TABLE.get(value.strip().casefold(), Role.UNKNOWN)


# ---------------------------------------------------------------------------
# 主校验入口
# ---------------------------------------------------------------------------


def _require_ref(value: Any, *, field: str, max_len: int) -> str:
    """校验一个「必须存在且非空」的标识字段。"""
    if value is None:
        raise ValidationFailed(field, "缺失")
    if isinstance(value, bool):
        raise ValidationFailed(field, "类型非法")
    if isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise ValidationFailed(field, "类型非法")
    cleaned = sanitize_text(text, max_len=max_len)
    if not cleaned:
        raise ValidationFailed(field, "净化后为空")
    return cleaned


def validate_inbound(
    raw: RawInbound | None,
    limits: Limits | None = None,
    *,
    now: float | None = None,
) -> MessageEnvelope:
    """把不可信的原始字段校验成 :class:`MessageEnvelope`。

    Args:
        raw: 未校验的原始字段。
        limits: 长度上限；``None`` 时使用默认值。
        now: 当前时间戳（秒）；``None`` 时取系统时间。注入是为了让测试可控。

    Raises:
        ValidationFailed: 任何必填字段不合法。这是**预期内的控制流**，
            调用方应当捕获并计一条「未审」记录，而不是当作故障。
    """
    if limits is None:
        limits = Limits()
    if raw is None:
        raise ValidationFailed("raw", "入站对象为空")

    reference_now = float(now) if isinstance(now, (int, float)) else time.time()

    platform = _require_ref(raw.platform, field="platform", max_len=limits.max_ref_chars)
    platform_id = _require_ref(
        raw.platform_id, field="platform_id", max_len=limits.max_ref_chars
    )
    group_ref = _require_ref(
        raw.group_ref, field="group_ref", max_len=limits.max_ref_chars
    )
    sender_ref = _require_ref(
        raw.sender_ref, field="sender_ref", max_len=limits.max_ref_chars
    )

    sender_name = sanitize_text(raw.sender_name, max_len=limits.max_name_chars)
    member_nickname = sanitize_text(
        getattr(raw, "member_nickname", None), max_len=limits.max_name_chars
    )
    sender_avatar = sanitize_avatar_url(getattr(raw, "sender_avatar", None))
    role = normalize_role(raw.role)
    role_source = getattr(raw, "role_source", None)
    if not isinstance(role_source, str) or role_source not in {
        ROLE_SOURCE_QQ_GROUP_MESSAGE,
        ROLE_SOURCE_GROUP_MESSAGE,
    } or role is Role.UNKNOWN:
        role_source = ""

    #: ⚠️ 这里刻意用 ``_ex`` 版把 ``clipped`` 取出来 —— ``message_id`` 是**不透明令牌**，
    #: 截断等于作废（见 :data:`_ID_MAX_DEFAULT` 的事故说明）。
    #: **不改变行为**（超过上限的值仍然截，不会把超长内容放进去），
    #: 但**必须留信号**：紧邻的正文那条链早就在用 ``sanitize_text_ex`` 拿 ``text_truncated``，
    #: 而这一条一直用**静默版** —— 于是"令牌被自己砍掉尾巴"一路没人知道，
    #: 最后表现为面板上一句无从解释的"撤回失败"。
    message_id, message_id_clipped = sanitize_text_ex(
        raw.message_id, max_len=limits.max_message_id_chars
    )
    if message_id_clipped:
        _warn_id_clipped(limits.max_message_id_chars, raw.message_id, message_id)

    text, text_truncated = sanitize_text_ex(raw.text, max_len=limits.max_text_chars)

    timestamp = _coerce_timestamp(raw.timestamp, now=reference_now)

    # 采集层的四个字段同样是**不可信输入**：结构可能非法、可能超长、
    # `msg_elements` 还可能是恶意构造的深层递归。解析器内部逐项做类型检查、
    # 长度截断与条数/深度限制。
    from .collect import parse_attachments, parse_card, parse_message_type
    from .collect_mention_struct import extract_mentioned_ids_from_struct
    from .collect_nested import parse_msg_elements_detailed
    from .collect_quote import (
        MESSAGE_TYPE_QUOTE,
        QK_NONE,
        QK_OPAQUE,
        QK_REFIDX,
        clean_quote_ref,
        parse_quoted_message_id,
        parse_quoted_ref,
        quoted_own_text,
        quoted_text_from_nodes,
        quote_ref_fingerprint,
    )

    # 引用 / 聊天记录可能因上限没读完 —— 连同文本一起取回**细分原因**
    # （单段超长 / 段数 / 嵌套层数 / 预算），好让上层如实报告这次送审
    # **不完整**、并说清是**哪一类**（对象是管理员，不是模型）。
    quoted_texts, quoted_reasons = parse_msg_elements_detailed(
        raw.msg_elements,
        max_items=limits.max_quoted,
        max_depth=limits.max_nest_depth,
        text_len=limits.max_text_chars,
    )

    # ---- 「被引用那条消息」的标识：权威路径优先，旧路径兜底 ------------------
    #: ★ 为什么改成两条路径（2026-10-12 用户实测：在群里引用一条图片消息发
    #: 「群守卫撤回」，机器人回「没看到你引用了哪条消息」——**用户明明引用了**）：
    #: 实测约 27% 的引用消息（最近 500 条里 18/66）在 ``msg_elements`` 里是平台
    #: **渲染好的扁平字符串**（``[{"content": "…"}]``）⇒ 旧路径恒为空，
    #: 且因为连"候选值"都看不见、**连告警都不打**（彻底静默），
    #: 于是把"平台没给可反查标识"说成了"你没引用"——**归因错误的提示比没有提示更糟**。
    #: ``message_scene.ext`` 的 ``ref_msg_idx`` 才是"被引用那条消息"的标识。
    quoted_ref, quoted_kind = parse_quoted_ref(getattr(raw, "raw_data", None))
    from_elements = parse_quoted_message_id(
        raw.msg_elements,
        max_items=limits.max_quoted,
        max_depth=limits.max_nest_depth,
    )
    if quoted_ref and quoted_kind == QK_REFIDX:
        pass                                     # 权威路径拿到可反查标识：优先用它
    elif from_elements:
        quoted_ref, quoted_kind = from_elements, QK_REFIDX
    elif quoted_kind == QK_OPAQUE or parse_message_type(raw.message_type) == MESSAGE_TYPE_QUOTE:
        #: 一个可反查标识都没拿到，但这消息**显示成引用**（或平台给了不可反查的值）
        #: ⇒ 只能说"这次没给可用标识"，**绝不能说"你没引用"**。
        #: 值本身不往下传（不透明标识不得当反查键，见 parse_quoted_ref 的纪律），
        #: 但**留一条可核对的痕**（指纹）—— 否则事后无从复核这次为什么没撤成。
        if quoted_ref:
            _log.info(
                "[N-Guard] 引用的消息只有不可反查的标识（指纹=%s）—— 撤回会如实告知",
                quote_ref_fingerprint(quoted_ref),
            )
        quoted_ref, quoted_kind = "", QK_OPAQUE
    else:
        quoted_ref, quoted_kind = "", QK_NONE

    #: 「按正文反查」用的被引用正文：``msg_elements`` 两种形态都试，取不到再退
    #: ``parallel_message``（用户指出；带 @显示名，与库里的 <@openid> 有偏差 ⇒ 兜底）。
    quoted_target_text = quoted_own_text(quoted_texts) or quoted_text_from_nodes(
        getattr(raw, "raw_data", None)
    )
    from .quoted_locator import quoted_target_attachments

    quoted_attachments = quoted_target_attachments(
        raw.msg_elements, max_items=limits.max_attachments
    )

    return MessageEnvelope(
        platform=platform,
        platform_id=platform_id,
        group_ref=group_ref,
        sender_ref=sender_ref,
        sender_name=sender_name,
        message_id=message_id,
        text=text,
        timestamp=timestamp,
        role=role,
        member_nickname=member_nickname,
        sender_avatar=sender_avatar,
        role_source=role_source,
        message_type=parse_message_type(raw.message_type),
        attachments=parse_attachments(raw.attachments, max_items=limits.max_attachments),
        omitted_attachments=(max(0, len(raw.attachments) - limits.max_attachments)
                             if isinstance(raw.attachments, (list, tuple)) else 0),
        card=parse_card(raw.ark_data, max_fields=limits.max_card_fields),
        quoted=quoted_texts,
        quoted_truncated=bool(quoted_reasons),
        quoted_truncated_reasons=quoted_reasons,
        # 正文被单段上限截短 —— 静默截断的报警信号（见 MessageEnvelope.text_truncated）
        text_truncated=text_truncated,
        # 被 @ 成员标识：**优先平台结构化的 mentions**（主路径），逐项零信任校验；
        # 取不到即为空——由命令层回退到从正文抠取（见 core/collect_mention_struct.py）。
        # ⚠️ 必须把配置的上限传下去：不传的话这里会按默认 10 截断，
        # 于是"配置调大到 50"对判定链路的 mentions 完全无效 ——
        # 而那是配置看起来生效、实际不生效的典型。
        mentions=extract_mentioned_ids_from_struct(
            raw.mentions, max_ids=limits.max_mention_ids
        ),
        quoted_message_id=quoted_ref,
        quoted_ref_kind=quoted_kind,
        quoted_target_text=quoted_target_text,
        quoted_target_attachments=quoted_attachments,
        # 「本条消息自己的可引用 ID」（``REFIDX_…``）—— 与上面那个**不同**：
        # 这个说的是"别人要引用**我**时该用哪个值"。它同样来自平台事件，
        # 同样过唯一的那套白名单（``clean_quote_ref``，按实测字符集）。
        # 取不到就是空串：上层（面板）如实说明"这条没有可引用 ID"，
        # 绝不用 message_id 顶替 —— 那正是这次要修的 bug。
        quote_ref=clean_quote_ref(raw.quote_ref),
    )


def _coerce_timestamp(value: Any, *, now: float) -> float:
    """把时间戳兜底到一个合理区间。

    容忍毫秒时间戳（平台实现不一致是常态），并拒绝未来时间与负数 ——
    时间戳会被用来算「消息已存在多久」，从而决定还能不能撤回，
    一个被污染的时间戳可以直接让撤回功能失效。
    """
    candidate: float | None = None
    if isinstance(value, bool):
        candidate = None
    elif isinstance(value, (int, float)):
        candidate = float(value)
    elif isinstance(value, str):
        try:
            candidate = float(value.strip())
        except (TypeError, ValueError):
            candidate = None

    if candidate is None or not math.isfinite(candidate):
        # NaN / inf 会**穿透所有大小比较**（NaN 与任何数比较都是 False），
        # 从而绕过下面的区间检查并污染整条时间线 —— 必须显式拦掉。
        return now

    # 明显是毫秒时间戳（约 2001 年以后的毫秒值）→ 换算成秒
    if candidate > 1e11:
        candidate = candidate / 1000.0

    if candidate < 0 or candidate > now + 300:
        return now
    return candidate
