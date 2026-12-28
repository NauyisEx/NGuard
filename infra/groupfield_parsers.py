"""群配置字段的**取值解析器** —— 从 ``infra/groupfields.py`` 拆出。

为什么单独成模块：``groupfields.py`` 已贴到 400 行兜底预算上限，而
"怎么把一个字符串解析成合法取值"与"有哪些字段、怎么呈现"本就是两件事。
拆开后加字段只动字段表，改解析规则只动这里。

所有解析器遵守同一条纪律：**非法取值一律抛 ``ValueError`` 并带可读原因，
绝不静默丢弃或截断** —— 静默丢弃会让"我填了却不生效"变成查不出来的问题。
"""

from __future__ import annotations

import re
from typing import Any

from core.models import ActionKind
from core.policy import RECALL_SCOPE_DESIGNATED, RECALL_SCOPE_OFF, RECALL_SCOPE_WINDOW


def _parse_durations(value: str) -> tuple[int, ...]:
    """递增禁言档位：逗号/分号/空白分隔的正整数秒数，返回**保序去重**元组。"""
    raw = str(value).replace("；", ",").replace("，", ",").replace(";", ",")
    tokens = [item.strip() for item in re.split(r"[,，；;\s]+", raw) if item.strip()]
    if not tokens:
        raise ValueError("请至少填一个档位（秒），例如：60,300,1800,7200")
    values: list[int] = []
    for token in tokens:
        try:
            seconds = int(token)
        except (TypeError, ValueError):
            raise ValueError(f"档位必须是整数秒：{token}") from None
        if not (1 <= seconds <= 2_592_000):
            raise ValueError("档位请填 1–2592000 秒（平台单次禁言上限 30 天）")
        if seconds not in values:
            values.append(seconds)
    return tuple(values)


def _parse_recall_scope(value: str) -> str:
    """连带撤回模式：off / designated / window。"""
    token = str(value or "").strip().lower()
    if token not in (RECALL_SCOPE_OFF, RECALL_SCOPE_DESIGNATED, RECALL_SCOPE_WINDOW):
        raise ValueError("连带撤回模式只能是 off（关闭）/ designated（只撤指认）/ window（窗口内全撤）")
    return token


def _parse_bool(value: str) -> bool:
    token = str(value).strip().lower()
    if token in ("1", "true", "on", "yes", "开启", "是", "开"):
        return True
    if token in ("0", "false", "off", "no", "关闭", "否", "关"):
        return False
    raise ValueError("布尔值请用：开启 / 关闭")


def _parse_time(value: str) -> str:
    """每日时段边界，严格存为本地墙钟的 ``HH:MM``。"""
    token = str(value or "").strip()
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", token):
        raise ValueError("时间请按 HH:MM 填写，例如 23:00")
    return token


def _make_int(low: int, high: int):
    def parse(value: str) -> int:
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError(f"请填 {low}–{high} 之间的整数") from None
        if not (low <= number <= high):
            raise ValueError(f"请填 {low}–{high} 之间的整数")
        return number

    #: ★ v0.67.2：把范围**挂在解析器上**，面板才能把「可填 1–50」写在界面上。
    #: 为什么挂在函数属性上：``FIELD_SPECS`` 里存的就是这个 parser，
    #: 另建一张范围表必然与解析器漂移（本项目"两处各算一遍"的老坑）。
    parse.bounds = (low, high)  # type: ignore[attr-defined]

    return parse


def _parse_formats(value: str) -> tuple[str, ...]:
    """格式清单：逗号/空格分隔 → 归一化小写元组。**不接受空**（空等于放弃了免转换优化）。"""
    raw = str(value).replace("；", ",").replace("，", ",").replace(";", ",")
    parts = tuple(dict.fromkeys(p.strip().lower().lstrip(".") for p in raw.replace(" ", ",").split(",") if p.strip()))
    if not parts:
        raise ValueError("请至少填一个格式，例如：jpeg,png,webp,gif")
    return parts


def _parse_image_format(value: str) -> str:
    token = str(value).strip().lower().lstrip(".")
    if token == "jpg":
        token = "jpeg"
    if token not in ("jpeg", "png"):
        raise ValueError("目标格式只能是 jpeg 或 png")
    return token


def _parse_text(value: str) -> str:
    """自由文本（提示词、模型 ID、收件人列表）。只做长度保护，不猜语义。"""
    text = str(value)
    if len(text) > 8000:
        raise ValueError("太长了（上限 8000 字）")
    return text


def _parse_recipients(value: str) -> str:
    """收件人列表：逗号 / 分号 / 换行分隔，统一成逗号分隔。**顺带校验格式**。

    宽松但**不静默丢弃**：给出看不出是邮箱的片段就报错，让填写的人当场知道。
    允许留空（表示"这个群不发邮件"）。
    """
    raw = str(value).replace(";", ",").replace("\n", ",").replace("，", ",")
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    for part in parts:
        if "@" not in part or part.startswith("@") or part.endswith("@"):
            raise ValueError(f"看着不像邮箱：{part}")
    return ",".join(parts)


def _parse_members(value: str) -> tuple[str, ...]:
    """成员标识列表：逗号 / 分号 / 换行分隔。**非法项报错，不静默丢弃**。

    成员标识是 QQ 开放平台的 openid（或等价的成员引用），字符集限定为
    ``[A-Za-z0-9_-]``。用户通常拿不到这个 ID，所以首选在群里由管理员用
    命令加人；这里的手填入口是给高级用法留的。非法片段必须当场报错 ——
    静默丢弃会让"我明明填了却不生效"变成查不出来的问题。
    """
    parts = [p.strip() for p in re.split(r"[,;，；\n]", str(value)) if p.strip()]
    bad = [p for p in parts if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", p)]
    if bad:
        raise ValueError("不像成员标识（只允许字母 / 数字 / _ / -）：" + "、".join(bad))
    return tuple(dict.fromkeys(parts))


#: 模型 id（= AstrBot 的 provider id）的**长度上限**。
_PROVIDER_ID_MAX = 128

#: **列表分隔符** —— 出现在一项里会把"一条配置"切成"两条"。
#: 那是比"填不进去"更隐蔽的失效：用户看不出自己填的东西被悄悄拆开了。
_LIST_SEPARATORS = ",;，；"


def _is_control(ch: str) -> bool:
    """是不是控制字符（C0 / DEL / C1）。含 ``\\t`` ``\\r`` ``\\n``。"""
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def _value_reject_reason(token: str, *, max_len: int = 0) -> str | None:
    """取值的**唯一判据**：合法则返回 ``None``，否则返回拒绝原因。

    判据是**黑名单**（只禁"会破坏语法"的字符），不是白名单 —— 这是本项目
    **第三次**在同一个坑上跌倒（前两次：openid 复用 message_id 的字符集、
    引用 id 复用 openid 的字符集），所以这次说清楚：

    * 模型 id 的真实形态由**用户环境**决定，任何"凭印象定的字符集"都会把真值拒掉。
      实测真实存在：``Free1/DeepSeek-V4-Flash[free]``（含 ``[]``）、
      ``Free6/入梦 Flash``（含**空格**与**中文**）。旧的窄白名单
      ``[A-Za-z0-9_\\-./:@]`` 把这两条**全部拒绝**，而它们恰是用户想用来
      **降本**的免费模型 —— 用户**没有任何合法写法**能把它们配进降级链。
    * 但要禁的必须**一个不漏**：列表分隔符（``,`` ``;`` ``，`` ``；``）与控制字符
      （含 ``\\n`` ``\\t``）一旦被放进来，**一条配置会变成两条**，是更隐蔽的失效。
      ⇒ 放宽的是"**接纳真值**"，**不是**"放宽安全边界"。

    ``max_len`` > 0 时限制长度。两端空白由调用方 ``strip``
    （"允许空格" ≠ "允许首尾空白"）。
    """
    if not token:
        return "不能为空"
    for ch in token:
        if ch in _LIST_SEPARATORS or _is_control(ch):
            return f"不能含 {ch!r}"
    if max_len and len(token) > max_len:
        return f"太长（上限 {max_len} 字）"
    return None


def _parse_providers(value: str) -> tuple[str, ...]:
    """模型 id **有序**列表：逗号 / 分号 / 换行分隔。

    顺序**就是降级优先级** —— 所以这里用 ``dict.fromkeys`` 去重时**保序**，
    绝不排序（排序会把用户精心排的"先用最便宜的"打乱）。

    取值的合法性由 :func:`_value_reject_reason` **一处**判定（黑名单，见其说明）：
    空格、``[]``、中文、``()``、``+``、``#`` 等**一律接受**。

    非法片段**当场报错**，不静默丢弃 —— 与 :func:`_parse_members` 同一条纪律：
    静默丢弃会让"我明明填了却不生效"变成查不出来的问题。
    """
    parts = [p.strip() for p in re.split(r"[,;，；\n]", str(value or "")) if p.strip()]
    bad = [p for p in parts if _value_reject_reason(p, max_len=_PROVIDER_ID_MAX)]
    if bad:
        raise ValueError(
            "不像模型 id（不允许列表分隔符「, ; ；」与控制字符；"
            "空格、[]、中文等是允许的）：" + "、".join(bad[:3])
        )
    return tuple(dict.fromkeys(parts))


def _parse_actions(value: str) -> tuple[ActionKind, ...]:
    """空勾选明确表示只记录普通违规，未知动作不能静默吞掉。"""
    from core.decision import parse_actions

    parts = [part.strip().lower() for part in str(value).split(",") if part.strip()]
    kinds = parse_actions(parts)
    if set(parts) != {kind.value for kind in kinds}:
        raise ValueError("处置动作支持撤回、警告、禁言和通知，可全部留空")
    return kinds
