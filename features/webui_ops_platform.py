"""操作台的**平台侧基础设施** —— 连接状态、参数校验、结果包装。

从 :mod:`features.webui_ops_view` 拆出（那支到 656 行，超了 400 行预算）。
按项目纪律 —— **逻辑膨胀要拆分，不抬预算**。切分边界按"跟谁打交道"划：

* 本模块：**跟平台握手之前**的事（状态判断、把用户输入洗干净、
  把结果包装成统一形状）—— 不关心任何具体操作；
* :mod:`features.webui_ops_actions`：**每个操作具体做什么**；
* :mod:`features.webui_ops_view`：面板入口与调度（页面、单发、批量）。

⚠️ 本模块承载一条**硬边界**（真机事实）
---------------------------------------
QQ 开放平台的客户端对象只存在于事件里（``event.bot``）。面板是 HTTP 驱动的，
**没有事件**，只能借用 ``PlatformCache.latest()``：最近一次事件见到的那个 bot。

> **AstrBot 重启后若还没有任何群消息进来，面板的发送/撤回/禁言一定失败。**

这不是缺陷（换任何插件都一样），但会表现成"功能坏了"。所以
:func:`platform_state` 把它做成一等公民：页面顶部可见、失败时给可操作建议。
"""

from __future__ import annotations

import time
from typing import Any, Mapping

from core.collect_quote import clean_quote_ref as collect_quote_clean_quote_ref
from core.log import get_logger
from core.models import (
    CODE_EXPIRED,
    CODE_FAILED,
    CODE_NOT_ENABLED,
    CODE_NOT_SUPPORTED,
    CODE_OK,
    CODE_PERMISSION_DENIED,
    CODE_RATE_LIMITED,
    CODE_SKIPPED,
    CODE_TIMEOUT,
)
from features.webui_ops_catalog import (
    CLEAN_ID_REF,
    CLEAN_MESSAGE_ID,
    CLEAN_USER_TOKEN,
    CLEAN_TEXT,
    KIND_INT,
    Operation,
)

_log = get_logger()

#: 单次送出的文本上限。平台侧另有更严格的内容限制，
#: 这里只拦住"明显不该发出去的长度"，避免把请求体撑爆。
MAX_TEXT_CHARS = 4000
#: 群 / 成员标识的长度上限（与校验层 ``max_ref_chars`` 同口径）。
MAX_REF_CHARS = 128
#: 二次确认的约定值。**后端校验**，不只靠前端。
CONFIRM_YES = "yes"

#: 结果码 → 人话。**每一条都要能让人知道下一步做什么**，而不只是"失败了"。
CODE_HINTS: dict[str, str] = {
    CODE_NOT_ENABLED: "该能力需要平台白名单，当前机器人尚未开通 —— 这不是故障，"
                      "是平台侧的接入状态。",
    CODE_PERMISSION_DENIED: "平台拒绝了这次操作：通常是机器人在群里没有管理员权限，"
                            "或该接口未对该应用开放。",
    #: ⚠️ 这里**不再**写"撤回是 2 分钟" —— 2026-10-06 真机实测表明平台并没有
    #: 执行那个时限（150 秒与 5702 秒的消息撤回都成功）。错误码 ``40064004``
    #: 本身才是唯一可靠的事实：**平台自己说超时了**。所以只说这一句，
    #: 不替平台补充一个我们猜的数字。完整实测表见
    #: ``features/moderation_common.RECALL_WINDOW_SECONDS``。
    CODE_EXPIRED: "平台判定「已超出消息撤回时限」（错误码 40064004），它不会执行这次撤回。",
    CODE_RATE_LIMITED: "触发了平台限频。等一会儿再试；批量操作请减少群数量。",
    CODE_TIMEOUT: "平台调用超时。消息**可能已经发出**，请到群里确认后再决定是否重发。",
    CODE_NOT_SUPPORTED: "当前平台不支持这个操作。",
    CODE_SKIPPED: "",   # "没执行"的原因由 detail 说清，不在这里重复
}


def service_of(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


# ---------------------------------------------------------------------------
# 平台连接状态（必须最先判定）
# ---------------------------------------------------------------------------


def platform_state(services: Mapping[str, Any]) -> dict[str, Any]:
    """面板能否真的驱动平台 —— 借用最近一次事件的 bot 对象（见模块文档）。"""
    cache = service_of(services, "platforms")
    if cache is None:
        return {
            "ready": False,
            "reason": "平台服务未装配（插件可能还在启动）",
            "hint": "稍等片刻后刷新本页。",
        }
    getter = getattr(cache, "latest", None)
    if not callable(getter):
        return {
            "ready": False,
            "reason": "平台服务不支持「取最近端口」",
            "hint": "当前 AstrBot 版本与插件不匹配，请检查日志。",
        }
    try:
        port = getter()
    except Exception as exc:
        _log.warning("[N-Guard] 取平台端口失败：%s", type(exc).__name__)
        port = None
    if port is None:
        return {
            "ready": False,
            "reason": "平台连接尚未建立：机器人还没有在本轮运行中收到过任何群消息",
            "hint": "平台客户端对象只来自消息事件。**在任意一个群里随便发一条消息**"
                    "（哪怕只发个「1」），再回到本页即可使用；"
                    "AstrBot 每次重启后都会回到这个状态。",
        }
    return {"ready": True, "reason": "", "hint": ""}


def port_of(services: Mapping[str, Any]) -> Any:
    """取端口；取不到返回 ``None``（调用方据此给**可读原因**，而不是抛异常）。"""
    cache = service_of(services, "platforms")
    getter = getattr(cache, "latest", None) if cache is not None else None
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        return None


def port_or_error(services: Mapping[str, Any], op_id: str) -> tuple[Any, dict[str, Any] | None]:
    """``(端口, 错误结果)`` —— 端口可用时错误结果为 ``None``。"""
    port = port_of(services)
    if port is not None:
        return port, None
    state = platform_state(services)
    return None, result(
        op_id, ok=False, code=CODE_NOT_SUPPORTED,
        detail=state["reason"], extra={"platform_hint": state["hint"]},
    )


# ---------------------------------------------------------------------------
# 参数校验（零信任：面板来的值同样是不可信输入）
# ---------------------------------------------------------------------------


def clean_ref(value: Any) -> str:
    """群 / 成员标识（openid）：非空、ASCII、长度受限、字符白名单。

    ⚠️ **不要用它校验 ``message_id``** —— 那是另一套字符集，见
    :func:`clean_message_id`。用错会 100% 拒绝真实值（2026-10-05 的事故）。

    为什么字符集要卡这么死：这些值会被拼进平台的 **URL 路径**，
    任意字符等于把请求路径交给调用方决定。口径与
    ``core.collect_mention.MENTION_ID_RE`` 一致（同一类值的同一套规矩）。
    """
    text = str(value or "").strip()
    if not text or len(text) > MAX_REF_CHARS or not text.isascii():
        return ""
    return text if all(c.isalnum() or c in "_-" for c in text) else ""


#: ``message_id`` 允许的字符。**实测出来的，不是猜的**：
#: 从运行库取 **1149 个真实 message_id**，用到的字符集恰好是
#: ``! - . 0-9 A-Z _ a-z``（长度 117–128）。
#: 形态是 ``ROBOT1.0_`` 开头，后半段含 ``-`` ``.`` ``!`` 三种符号。
#: （示例用全 ``A`` 的**虚构值**代替真值 —— 真值属于运行数据，不进源码。）
#:
#: ⚠️ **为什么不能复用 :func:`clean_ref`**：那套白名单是给群/成员 openid 的
#: （``[A-Za-z0-9_-]``），**不含 ``.`` 与 ``!``** —— 拿它校验 message_id 会
#: **把 1149 个真实值全部拒绝（100%）**，表现成"复制了两个都说不是平台下发的
#: message_id"，而**真值就在眼前**。这是"猜格式"而不是"查格式"的代价。
#:
#: 安全性：这些字符拼进 URL 路径段都安全（不含 ``/ ? # % &`` 与空白，
#: 调用方改不掉请求路径）。
_MESSAGE_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "_-!."
)

#: ``message_id`` 的长度上限。**实测真实长度是 117 与 137 两种。**
#:
#: ⚠️ 不能沿用 ``MAX_REF_CHARS``（128）—— 那会把**137 位**的真实值截掉尾巴
#: （2026-10-09 的真事故：令牌截断即作废，全库 2915 行撤回全部失败）。
#:
#: ⚠️ 也别信旧注释里那句"实测 117–128"：那个 **128 是上面那个 bug 截出来的产物**，
#: 不是平台事实。**拿"已经被自己污染过的数据"去定上限，会把 bug 固化成合法形态。**
MAX_MESSAGE_ID_CHARS = 256


def clean_message_id(value: Any) -> str:
    """平台下发的消息 ID：非空、ASCII、长度受限、按**实测字符集**校验。

    与 :func:`clean_ref` 分开是刻意的 —— 两者字符集不同，
    合并成一个"通用标识校验"正是本次事故的成因（用一个的口径去管另一个）。
    """
    text = str(value or "").strip()
    if not text or text in (".", ".."):
        return ""
    if len(text) > MAX_MESSAGE_ID_CHARS or not text.isascii():
        return ""
    return text if all(c in _MESSAGE_ID_CHARS for c in text) else ""


def clean_text(value: Any) -> str:
    """文本参数：去掉控制字符（它们能伪造日志与终端输出），再截到上限。"""
    text = str(value or "")
    text = "".join(c for c in text if c in "\n\t" or ord(c) >= 32)
    return text.strip()[:MAX_TEXT_CHARS]


#: 「**可引用 ID**」的校验 —— 直接**再导出**领域层那一份，不在此处另写一个。
#:
#: 为什么必须同源：这是**第三种**平台标识，字符集与前两种都不同
#: （``REFIDX_`` + ``A-Za-z0-9+/_``，实测 135 字符、含 ``+`` 与 ``/``）。
#: 本项目已经因为"看起来都是 ID 就复用同一套白名单"踩过两次
#: （``message_id`` 被 100% 拒、模型 id 被全拒），所以这里刻意**不复制实现**：
#: 三个入口（面板输入 / 平台事件 / 原始 payload）都走
#: :func:`core.collect_quote.clean_quote_ref` 一处，改口径只改一处。
clean_quote_ref = collect_quote_clean_quote_ref


def clean_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(number, maximum))


def clean_user_token(value: Any) -> str:
    """「**用户在面板里手填的标识**」的清洗 —— 宽松，语义校验交给执行层。

    为什么宽松（这是 2026-10-05 第二次修的核心）
    -------------------------------------------
    这个格子要能装下**所有用户会合理填进来的东西**：

    * 完整的可引用 ID（``REFIDX_…``，135 字符、含 ``+`` ``/``）；
    * 短句柄 ``1`` / ``2``（= 本群最近第 N 条）—— 让用户**不必碰那个长 ID**；
    * 「原始记录」里的记录号 ``#2926``；
    * 填错格子的值（老界面把 ``REFIDX_…`` 填进「被动回复的消息 ID」）。

    只做"去控制字符 + 长度上限"，**不判断格式**。
    真正的合法性判断在 :func:`features.webui_ops_actions.do_send` 里做 ——
    在那里可以给出**带下一步的**错误（"填 1 表示最近一条"）。

    ⚠️ 为什么"在这里判格式"是错的（它是本轮事故的第二层）
    ----------------------------------------------------
    1. 判错了会**静默清空**：``quote_ref`` 曾被交给 ``clean_ref``
       （openid 的窄白名单，``[A-Za-z0-9_-]{1,64}``）⇒ ``REFIDX_…`` 被全清
       ⇒ 下游拿到空串 ⇒ 引用不生效，**三轮没查出来**；
    2. 即使判对了，**下游那些"容错/解析"分支也全成了死代码**:
       ``1`` / ``#2926`` / 填错格子的 ``REFIDX_…`` 都在这里就被清掉，
       执行层**根本见不到原来的输入**，无从"看懂用户的意图"；
    3. 被清空的值最后会被报成"**你没填**"（而不是"填得不对"）——
       用户第一句反驳必然是"我明明填了"。

    ⇒ 这一层只问"用户填了东西吗"，执行层回答"填的对不对、不对该怎么办"。
    """
    return clean_text(value)[:256]


#: 校验器注册表 —— ``params_of`` **按清单声明的名字取**，绝不按参数名猜。
#:
#: 名字常量定义在 :mod:`features.webui_ops_catalog`（清单侧），
#: 与参数声明放在一起 —— "这个参数该用什么校验"是**清单的一部分**。
CLEANERS: dict[str, Any] = {
    CLEAN_TEXT: clean_text,
    CLEAN_ID_REF: clean_ref,
    CLEAN_MESSAGE_ID: clean_message_id,
    CLEAN_USER_TOKEN: clean_user_token,
}


def params_of(op: Operation, raw: Mapping[str, Any]) -> dict[str, Any]:
    """按清单里的定义校验并归一化参数 —— **清单是唯一来源**，不在这里另抄一遍。

    另抄一遍的后果不是"多写几行"，而是**漂移**：清单里改了一个参数的名字或范围，
    这里没跟着改，于是面板上画得出控件、后端却不认。

    ⚠️ **校验器由参数自己声明（``spec.clean``），不按名字猜。**
    曾经这里是 ``spec.name.endswith("_ref") or spec.name == "reply_to"`` ——
    按名字猜类型的后果见 :data:`CLEANERS` 上方的说明：``quote_ref``
    被交给 openid 的白名单，REFIDX 被**静默清空**，引用功能三轮不生效。
    按名字猜 == "不同类的值复用同一套白名单"换了个形态出现。
    """
    out: dict[str, Any] = {}
    for spec in op.params:
        value = raw.get(spec.name, spec.default)
        if spec.kind == KIND_INT:
            out[spec.name] = clean_int(
                value, int(spec.default or 0), minimum=spec.minimum, maximum=spec.maximum
            )
            continue
        cleaner = CLEANERS.get(getattr(spec, "clean", CLEAN_TEXT))
        if cleaner is None:
            # 声明了一个不存在的校验器 = 代码缺陷（静态检查 H 也守着）。
            # **绝不能默默按文本处理** —— 那等于把用户的输入悄悄放宽或清空。
            _log.error(
                "[N-Guard] 参数 %s.%s 声明了未知校验器 %r，已按最严格的文本处理",
                op.op_id, spec.name, getattr(spec, "clean", None),
            )
            cleaner = clean_text
        out[spec.name] = cleaner(value)
    return out


def validate(op: Operation, params: Mapping[str, Any]) -> str:
    """返回错误说明；通过则返回空串。"""
    for spec in op.params:
        if not spec.required or spec.kind == KIND_INT:
            # int 类的 0 是**合法值**（解除禁言），不能按"空"判掉
            continue
        if not str(params.get(spec.name) or "").strip():
            # ⚠️ 措辞必须覆盖**两种**可能：参数校验器可能在 ``params_of`` 里
            #    把"填得不对"的值清成了空串，到这里就只剩"空"这一个事实。
            #    只说"缺少必填参数"会把用户往错的方向推 —— 他的第一反应必然是
            #    "我明明填了"（而他是对的），然后整段排查都跑偏。
            #    **报错不能把两种根因说成一种。**
            #
            #    并且把该参数自己的 ``hint`` 带上：那段文案本来就是"下一步怎么做"，
            #    而且**只有一处维护**（清单里）。不带上它，就会出现
            #    "泛泛的提示盖掉了参数专属指引"这种退化 —— 撤回那条的
            #    「去原始记录页点那一行的撤回按钮」就是这么被盖掉的。
            detail = (
                f"「{spec.label}」为空，或填的值不是平台下发的形态。"
                "如果确实填过，多半是粘贴时字符不完整/抄错了 —— "
                "用页面上的「复制」按钮重新取一次最省事（比手工抄写可靠）。"
            )
            if spec.hint:
                detail += "　" + spec.hint
            return detail
    if op.op_id in ("send_message", "recheck_text") and not params.get("text"):
        return "内容不能为空。"
    return ""


# ---------------------------------------------------------------------------
# 结果包装
# ---------------------------------------------------------------------------


def result(op_id: str, *, ok: bool, code: str = CODE_OK, detail: str = "",
           extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """统一结果形状。``code`` 是机器可判的原值，``hint`` 是**人话**。"""
    body: dict[str, Any] = {
        "op_id": op_id,
        "ok": bool(ok),
        "code": str(code),
        "detail": str(detail or ""),
        "hint": CODE_HINTS.get(str(code), ""),
        "at": time.time(),
    }
    if extra:
        body.update(extra)
    return body


def from_action(op_id: str, action: Any,
                extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """把 ``ActionResult`` 原样搬进结果体 —— **不美化、不改判**。"""
    return result(
        op_id,
        ok=bool(getattr(action, "ok", False)),
        code=str(getattr(action, "code", CODE_FAILED)),
        detail=str(getattr(action, "detail", "") or ""),
        extra=extra,
    )


__all__ = [
    "CODE_HINTS", "CONFIRM_YES", "MAX_MESSAGE_ID_CHARS", "MAX_REF_CHARS",
    "CLEANERS", "MAX_TEXT_CHARS", "clean_int", "clean_message_id",
    "clean_quote_ref", "clean_user_token", "clean_ref", "clean_text",
    "from_action", "params_of", "platform_state", "port_of", "port_or_error",
    "result", "service_of", "validate",
]
