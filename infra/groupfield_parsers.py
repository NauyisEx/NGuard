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
from core.policy import MODE_FULL, MODE_NOTIFY_ONLY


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


def _parse_bool(value: str) -> bool:
    token = str(value).strip().lower()
    if token in ("1", "true", "on", "yes", "开启", "是", "开"):
        return True
    if token in ("0", "false", "off", "no", "关闭", "否", "关"):
        return False
    raise ValueError("布尔值请用：开启 / 关闭")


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


def _parse_mode(value: str) -> str:
    token = str(value).strip().lower()
    if token not in (MODE_FULL, MODE_NOTIFY_ONLY):
        raise ValueError(f"请填 {MODE_FULL}（全权）或 {MODE_NOTIFY_ONLY}（只上报）")
    return token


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


#: 模型 id（= AstrBot 的 provider id）与额度组名的**长度上限**。
_PROVIDER_ID_MAX = 128
_CONCURRENCY_GROUP_MAX = 64

#: **列表分隔符** —— 出现在一项里会把"一条配置"切成"两条"。
#: 那是比"填不进去"更隐蔽的失效：用户看不出自己填的东西被悄悄拆开了。
_LIST_SEPARATORS = ",;，；"


def _is_control(ch: str) -> bool:
    """是不是控制字符（C0 / DEL / C1）。含 ``\\t`` ``\\r`` ``\\n``。"""
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def _value_reject_reason(token: str, *, extra: str = "", max_len: int = 0) -> str | None:
    """取值的**唯一判据**：合法则返回 ``None``，否则返回拒绝原因。

    判据是**黑名单**（只禁"会破坏语法"的字符），不是白名单 —— 这是本项目
    **第三次**在同一个坑上跌倒（前两次：openid 复用 message_id 的字符集、
    引用 id 复用 openid 的字符集），所以这次说清楚：

    * 模型 id 的真实形态由**用户环境**决定，任何"凭印象定的字符集"都会把真值拒掉。
      实测真实存在：``Free1/DeepSeek-V4-Flash[free]``（含 ``[]``）、
      ``Free6/入梦 Flash``（含**空格**与**中文**）。旧的窄白名单
      ``[A-Za-z0-9_\\-./:@]`` 把这两条**全部拒绝**，而它们恰是用户想用来
      **降本**的免费模型 —— 用户**没有任何合法写法**能把它们配进降级链 / 并发额度。
    * 但要禁的必须**一个不漏**：列表分隔符（``,`` ``;`` ``，`` ``；``）与控制字符
      （含 ``\\n`` ``\\t``）一旦被放进来，**一条配置会变成两条**，是更隐蔽的失效。
      ⇒ 放宽的是"**接纳真值**"，**不是**"放宽安全边界"。

    ``extra`` 里的字符额外禁（并发额度自己的语法分隔符：``=`` / ``@``）；
    ``max_len`` > 0 时限制长度。两端空白由调用方 ``strip``
    （"允许空格" ≠ "允许首尾空白"）。
    """
    if not token:
        return "不能为空"
    for ch in token:
        if ch in _LIST_SEPARATORS or ch in extra or _is_control(ch):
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


#: 「模型并发额度」的一项：``provider_id=槽位数`` 或 ``provider_id=槽位数@额度组名``。
#:
#: 为什么解析放在这里（而不是塞进 ``infra/model_pool.py``）：本模块是所有
#: "把一个字符串解析成合法取值"的唯一去处，纪律是**非法取值抛可读的 ValueError**。
#: 并发池是运行期组件，它不该反过来实现一套自己的解析器 ——
#: 那样"面板校验"与"运行期解析"就会是两份实现，必然漂移。
#:
#: 为什么额度维度是**组**而不是模型：见 ``infra/model_pool.py`` 模块开头的
#: "同一 key 上两个模型各放行一份 = 相加超账号上限"。解析器这里只负责还原
#: 用户声明的组名，语义由池实现。
#:
#: ⚠️ 这里**不写字符集白名单**（旧的 ``_CONCURRENCY_ITEM_RE`` 把
#: ``Free6/入梦 Flash`` 这类真实 id 全拒了）—— 合法性只由
#: :func:`_value_reject_reason` 一处判定；本类**额外**禁的只有它自己的语法分隔符：
#: provider_id 禁 ``=``、额度组名禁 ``=`` 与 ``@``。
_CONCURRENCY_HINT = (
    "并发额度请写成「模型=槽位数」或「模型=槽位数@额度组名」，例如 "
    "zhipu/glm-4.6v-flash=1 或 Free1/xxx=4@my-key；收到："
)

#: 槽位数：1–4 位数字（与旧版一致 —— 放宽的是 id，不是数字本身）。
_SLOTS_RE = re.compile(r"\d{1,4}")


def _split_concurrency_item(raw: str) -> tuple[str, str, str]:
    """把一项拆成 ``(provider_id, 槽位数字串, 额度组名)``（组名可能为空串）。

    **黑名单判据**（见 :func:`_value_reject_reason`）：只禁列表分隔符与控制字符，
    外加并发语法自己的分隔符（provider_id 禁 ``=``、组名禁 ``=`` / ``@``）。
    其余一律接受 —— 含空格、``[]``、中文（真实 id ``Free6/入梦 Flash``）。

    逐段校验即可覆盖整串：按**第一个** ``=`` 与 **第一个** ``@`` 拆开后，
    pid / 槽位 / 组名 各判一次 —— 任何落在中间的分隔符或控制字符都会落进
    其中一段并被拒（槽位段只认数字，最严），所以不必再对整串另做一次预检。

    非法项**当场抛可读的 ValueError**，绝不静默改写。
    """
    pid, sep, rest = raw.partition("=")
    if not sep:
        raise ValueError(_CONCURRENCY_HINT + (raw or "（空）"))
    pid = pid.strip()
    reason = _value_reject_reason(pid, extra="=", max_len=_PROVIDER_ID_MAX)
    if reason:
        raise ValueError(f"模型 id 不对（{reason}）：{pid!r}。{_CONCURRENCY_HINT}{raw}")
    slots_text, at, group_text = rest.partition("@")
    slots_text = slots_text.strip()
    if not _SLOTS_RE.fullmatch(slots_text):
        raise ValueError(f"槽位数请填 1–4 位数字：{raw}")
    group = group_text.strip()
    if at and not group:
        raise ValueError(f"「@」后面要写额度组名（不写就整段删掉）：{raw}")
    reason = _value_reject_reason(group, extra="=@", max_len=_CONCURRENCY_GROUP_MAX)
    if group and reason:
        raise ValueError(f"额度组名不对（{reason}）：{raw}")
    return pid, slots_text, group


def _parse_concurrency_entry(value: str) -> tuple[str, int, str]:
    """解析一项并发额度声明，返回 ``(provider_id, 槽位数, 额度组名)``。

    ``provider_id=1`` → 组名默认取 provider_id 本身（**一个 provider 通常 = 一个 key**）；
    ``provider_id=4@my-key`` → 显式并入 ``my-key`` 组（同一 key 上的多个模型必须这样写，
    否则各放行一份、相加仍超账号上限）。

    非法项**当场抛可读错误**，不静默丢弃 —— 与 :func:`_parse_providers` 同一条纪律：
    静默丢弃会让"我明明配了并发数却不生效"变成查不出来的问题。
    """
    raw = str(value or "").strip()
    pid, slots_text, group = _split_concurrency_item(raw)
    slots = int(slots_text)
    if slots <= 0:
        raise ValueError(f"槽位数要 ≥ 1（0 表示「不限」，请直接把这一项删掉）：{raw}")
    return pid, slots, (group or pid)


def concurrency_entry_unlimited(value: str) -> str | None:
    """这一项是不是**显式写了 0**（``provider=0`` / ``provider=0@组``）？是则返回 provider_id。

    为什么不干脆放宽 :func:`_parse_concurrency_entry`：那两处的**目的相反**。
    面板要把它当场顶回去（"0 表示不限，请删掉这一项"比"我替你填一个数"清楚）；
    而运行期**不许抛**，且不能把"用户显式写的不限"与"手滑打错的垃圾"记成同一条问题 ——
    前者是意图，后者是意外丢失（把意图混进告警里，等于又把它藏起来一次）。
    """
    raw = str(value or "").strip()
    try:
        pid, slots_text, _group = _split_concurrency_item(raw)
    except ValueError:
        return None
    return pid if slots_text == "0" else None


def _parse_concurrency_list(values: Any) -> dict[str, tuple[int, str]]:
    """把并发额度清单解析成 ``{provider_id: (槽位数, 额度组名)}``。

    接受 ``list`` / ``tuple`` / 多行字符串（面板两种提交形态都可能出现）。
    同一 provider 重复声明取**最后一次**（后写的覆盖先写的）——
    与"配置库里后写的赢"一致，避免出现"到底哪一行算数"的歧义。

    **同一个额度组声明了不同槽位数 ⇒ 当场报错**（不是取最后一条）：额度组代表
    "同一份凭证"，两个数字不可能同时成立，而"取最后一条"会**无声**地把用户写在
    前面那个数字丢掉 —— 表现就是"我明明写了 4，实际只有 2"，且界面上看不出异常。
    """
    if values is None:
        return {}
    if isinstance(values, str):
        parts = [p for p in re.split(r"[,;，；\n]", values) if p.strip()]
    elif isinstance(values, (list, tuple, set)):
        parts = [str(p) for p in values if str(p).strip()]
    else:
        parts = [str(values)]
    out: dict[str, tuple[int, str]] = {}
    #: 额度组 → (首次声明的 provider, 槽位数)。用来判"同组不同槽位"。
    declared: dict[str, tuple[str, int]] = {}
    for part in parts:
        pid, slots, group = _parse_concurrency_entry(part)
        seen = declared.get(group)
        if seen is not None and seen[1] != slots:
            raise ValueError(
                f"同一个额度组「{group}」被声明了不同的槽位数："
                f"{seen[0]}={seen[1]}@{group} 与 {pid}={slots}@{group}。"
                f"额度组代表同一份凭证，只能有一个额度 —— "
                f"请把这两项改成相同的数字，或给其中一个换一个组名（@组名）。"
            )
        declared[group] = (pid, slots)
        out[pid] = (slots, group)
    return out


def _parse_actions(value: str) -> tuple[ActionKind, ...]:
    """处置动作：逗号分隔（面板的多选框组提交时也用它连接勾中的值）。

    **一个都不勾 → 报错，而不是"什么都不做"。**
    这是刻意的：空值如果被接受，用户以为"我选了空 = 不处置"，
    实际却可能落回整套默认动作，属于静默失效。"只通知不动手"有专门的表达
    —— ``enforcement_mode=notify_only``。所以这里必须抛可读错误，
    让面板能当场提示"请至少勾一个动作"。
    """
    from core.decision import parse_actions

    kinds = parse_actions([part.strip() for part in str(value).split(",") if part.strip()])
    if not kinds:
        raise ValueError("请填动作名，逗号分隔：recall,warn,mute,notify")
    return kinds
