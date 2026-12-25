"""模型调用的**失败原因分类与归因** —— 从 :mod:`infra.llm` 拆出。

为什么单独成模块
----------------
``infra/llm.py`` 贴着 400 行预算，而"这次调用为什么没成功、下一步该做什么"
与"怎么把一个 provider 调起来"本就是两件事：前者是**纯判定 + 纯文案**，
可以脱离网络与框架单测。

为什么必须分类（2026-10-06 的事故教训）
---------------------------------------
用户换上智谱免费模型后「哪里都用不了」。真正的原因是**平台在输入端做了内容过滤**
（HTTP 400 + ``code 1301``），而当时的日志只记了 ``type(exc).__name__`` ——
**平台原话一个字都没留下**，于是"提示词被拒"与"网络断了"长得一模一样。

另一类是限流（HTTP 429 + ``code 1302``，官方口径是"同一时刻正在处理中的请求数"）。
两者的处置**完全相反**：限流要退避、不要重试；内容过滤重试无用、要改提示词。
混成一句 ``error`` 就等于什么都没说 —— 所以这里把它们分成两类，并各配一句
**带下一步**的说明。

三条口径（都写在数据里，不散落在代码里）
----------------------------------------
1. :data:`FAILURE_REASONS` = 降级链认为"这次没成功"的原因（**含**限流与内容过滤）；
2. :data:`TRIP_REASONS` = 会计入**熔断**的原因（**不含**内容过滤与断网：前者是
   提示词被拒、后者是本机网络断了，两者都不是"模型不健康"，把它们算进熔断会给
   一个健康的模型发"已暂停使用"的错误邮件）；
3. ``busy`` **不属于** :data:`FAILURE_REASONS` —— 它表示"没排上队"，
   不是"模型不行"（见 :mod:`infra.model_pool`）。
"""

from __future__ import annotations

from typing import Any

# -- 失败原因（2026-10-05 新增）------------------------------------------------
#
# 为什么必须把"为什么没拿到回复"交出来：``chat()`` 原先只返回 ``str | None``，
# 而上层要按**原因**做决策 —— 用户的原话是
# 「只有这个超时之后才去调用下一个」。返回 ``None`` 时，
# "超时"、"连接被拒"、"模型返回空"三种情况长得一模一样，无法区分。
#
# 另外 ``None`` 还有一个更隐蔽的问题：它把"没配模型"和"调用了但失败"
# 混在一起，而这两件事的处置完全不同（前者要提醒去配置，后者要降级/熔断）。
REASON_OK = "ok"                        #: 拿到了非空回复
REASON_TIMEOUT = "timeout"              #: 超时（用户明确要求据此降级）
REASON_ERROR = "error"                  #: 抛异常（连接失败 / 上游 5xx / 鉴权错）
REASON_EMPTY = "empty"                  #: 调用成功但没拿到任何文本
REASON_NOT_CONFIGURED = "not_configured"  #: 没配模型，或按 id 取不到 provider

# -- 2026-10-06 新增：两类**需要分开归因**的失败，外加一个"不是失败"的忙 ------
REASON_RATE_LIMITED = "rate_limited"    #: 并发/频率超限（429 / 1302）—— 不重试，改换候选 + 组冷却
REASON_CONTENT_FILTER = "content_filter"  #: 提示词被平台内容过滤拒绝（400 / 1301）—— 重试无用
REASON_BUSY = "busy"                    #: 并发池没空槽 —— **不是失败**（见下）
REASON_INVALID_OUTPUT = "invalid_output"  #: 拿到了回复，但无法解析成审核结论

# -- 2026-10-17 新增：断网闸门 ------------------------------------------------
#
# 用户原话：「我部署的机器上就是可能偶尔有几秒到数十秒网络断开，然后再自动连接。」
# 连续多次**网络级**失败之后闸门打开（见 :mod:`infra.llm_outage`），此后调用方
# **直接返回这个原因、不碰模型** —— 断网期间每条消息各等一轮超时没有意义，
# 只会把消息处理线整条拖住。
#
# ⚠️ 它与 ``REASON_TIMEOUT`` 的区别必须说清：
#   * ``timeout``  = 我发出去了，上游没在期限内回来（可能上游忙、也可能丢包）；
#   * ``network_down`` = **根因已经定位在本机网络**（连不上 / DNS 失败 / 连接重置），
#     且已经**主动停止调用**。两者的下一步完全不同（一个查模型，一个查网络）。
REASON_NETWORK_DOWN = "network_down"    #: 本机网络不可用 —— 已暂停调用，恢复后自动继续

#: 会被降级链视为"这次调用没成功"的原因集合。
#:
#: ⚠️ **"模型判定内容违规"不在这里** —— 那是成功的调用（拿到了回复）。
#: 混进来的话，降级链会在模型正确地报出违规时反而去叫更贵的模型。
#:
#: ⚠️ **``busy`` 也不在这里**：它表示"没排上队"，不是"模型不行"。
#: 混进来就会把"忙"当成"坏" —— 而用户明确要求 busy **不算失败 / 不计熔断**。
#:
#: ``network_down`` **在这里**：确实没拿到回复，链该如实记一笔（但**不计熔断**，
#: 见 :data:`TRIP_REASONS` —— 断网不是模型的错）。
FAILURE_REASONS = frozenset(
    {
        REASON_TIMEOUT,
        REASON_ERROR,
        REASON_EMPTY,
        REASON_NOT_CONFIGURED,
        REASON_RATE_LIMITED,
        REASON_CONTENT_FILTER,
        REASON_NETWORK_DOWN,
    }
)

#: **会计入熔断**的失败原因（:class:`infra.model_breaker.ModelBreaker`）。
#:
#: 与 :data:`FAILURE_REASONS` 的差别只有两项：
#:
#: * **内容过滤不算模型不健康**：平台拒绝的是**提示词**，模型本身是好的；
#:   把它计进熔断会让一个完全正常的模型被"暂停使用 300 秒"，而运维收到的邮件
#:   还会说"模型已暂停使用"——那是错误归因。内容过滤仍应**降级**，但它在面板/邮件里
#:   归到"提示词问题"（用户明确要求的口径）。
#: * **断网不算模型不健康**：网络断的是**本机**。若按模型记账，一次 30 秒断网
#:   会把链上**每个**候选都记成"连续失败 → 停用 300 秒"并逐封发信 ——
#:   真恢复时所有模型都在熔断里，等于把断网放大成"全部模型都坏了"。
TRIP_REASONS = frozenset(
    FAILURE_REASONS - {REASON_CONTENT_FILTER, REASON_NETWORK_DOWN, REASON_INVALID_OUTPUT}
)

#: 归因文案 —— **唯一来源**。日志 / 面板 / 告警邮件共用一处，
#: 否则三处各写一份必然漂移（"日志说限流、邮件说不健康"）。
REASON_LABELS: dict[str, str] = {
    REASON_OK: "成功",
    REASON_TIMEOUT: "调用超时",
    REASON_ERROR: "调用出错",
    REASON_EMPTY: "模型返回空",
    REASON_NOT_CONFIGURED: "没有可用的模型（未配置 / 取不到）",
    REASON_RATE_LIMITED: "并发或频率超限（平台限流）",
    REASON_CONTENT_FILTER: "判定提示词被平台内容过滤拒绝",
    REASON_BUSY: "并发额度已满（没排上队）",
    REASON_NETWORK_DOWN: "本机网络不可用（已暂停调用）",
    REASON_INVALID_OUTPUT: "回复无法解析为有效审核结论",
    "disabled": "已暂停使用（跳过）",
}

#: 每一类失败对应的**下一步**（可操作的一句话）。用户要的是"怎么办"，不是错误码。
REASON_NEXT_STEPS: dict[str, str] = {
    # 2026-10-17 重写：旧文案只写「上游太慢，可调大超时」——
    # 那是**按次数重试**时代的结论。现在超时会先在同一个候选上按退避阶梯
    # 自动重试到用尽预算，而且用户实测的常见成因是**本机断网几秒到数十秒**
    # （那种情况调大超时一点用都没有：请求永远不返回，只是等得更久）。
    REASON_TIMEOUT: (
        "已**自动重试到用尽预算**（同一候选 + 退避阶梯）仍没拿到回复。"
        "两种成因要分开看：**丢包/断网**（本机网络断了几秒到数十秒）——"
        "调大「模型调用超时」**对丢包无效**，它只是让你等得更久；"
        "网络本身才是要查的，预算见「断网重试预算」。"
        "**上游确实慢** —— 才值得调大「模型调用超时」，或把该模型移到降级链后面。"
    ),
    REASON_NETWORK_DOWN: (
        "**本机网络不可用**（连不上 / DNS 解析失败 / 连接被重置）。"
        "已连续多次网络级失败，**主动暂停调用**、不再逐个等超时；"
        "冷却到点会自动放一条探针试探，通了就自动继续（消息不会丢，会补判）。"
        "要查的是本机网络 / 代理 / DNS，不是模型服务。"
    ),
    REASON_ERROR: "上游报错或网络不通。稍后自动重试；持续如此请检查模型服务或用另一个候选。",
    REASON_EMPTY: "拿到了空回复（常见于首次建连接抖动），已自动重试一次。",
    REASON_NOT_CONFIGURED: "去「群与绑定 → 某个群 → 配置」选一个判定模型。",
    REASON_RATE_LIMITED: (
        "并发/频率超限（HTTP 429 / 平台码 1302）。**本次不重试**，"
        "已对整个额度组冷却退避；请把「模型并发额度」调小（免费模型建议 1），"
        "或让不同的 key 各自成一个额度组。"
    ),
    REASON_CONTENT_FILTER: (
        "判定提示词被平台内容过滤拒绝（code 1301）。**重试无用**："
        "请修改判定提示词（换掉触发过滤的指代写法），或换一个不做此类过滤的模型；"
        "注意这是**提示词被拒**，不是模型不健康。"
    ),
    REASON_INVALID_OUTPUT: "中转站返回了内容，但无法解析成审核结论；已尝试其他线路，请检查模型兼容性或返回格式。",
    REASON_BUSY: (
        "并发额度已满，为避免拖住判定热路径而**直接放弃本次**（不计失败）。"
        "可调大「模型并发额度」/「并发等待上限」，或增加候选模型。"
    ),
}

#: 平台限流的**特征串**。实测（用户取证 §1.1 / §1.3）：智谱在响应体里给
#: ``{"contentFilter":[...],"error":{"code":"1301",...}}``（内容过滤）与
#: 超限时的 HTTP 429 / code 1302。这里做**子串匹配**而不是解析 JSON ——
#: 异常文本的形态取决于 SDK 怎么拼，逐字去 parse 反而会漏（"以为没限流"）。
_RATE_LIMIT_MARKERS = ("429", "1302", "速率限制", "频率限制", "rate limit", "too many requests")
_CONTENT_FILTER_MARKERS = (
    "400",
    "1301",
    "contentfilter",
    "content filter",
    "不安全或敏感内容",
    "敏感内容",
)

#: 平台原话在日志里截断的长度。200 字足够看清是什么错，又不会把日志刷爆。
DETAIL_LOG_LIMIT = 200


def clip_detail(text: Any, limit: int = DETAIL_LOG_LIMIT) -> str:
    """把平台原话压成一行可读文本（供日志 / 面板 / 邮件）。"""
    value = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


def is_rate_limited(text: Any) -> bool:
    """异常文本是否表示"限流/并发超限"。大小写不敏感。"""
    low = str(text or "").lower()
    return any(marker.lower() in low for marker in _RATE_LIMIT_MARKERS)


def is_content_filter(text: Any) -> bool:
    """异常文本是否表示"被平台内容过滤拒绝"。

    ⚠️ 判据里的 ``contentFilter`` / ``1301`` 是**平台原话**，不是猜的
    （用户取证 §1.1 有原样响应体）。含 ``敏感内容`` 也认 ——
    平台把同一件事写成多种措辞。
    """
    low = str(text or "").lower()
    return any(marker.lower() in low for marker in _CONTENT_FILTER_MARKERS)


def retry_after_of(text: Any) -> float | None:
    """从异常文本里抠出 ``Retry-After`` 秒数。抠不到返回 None。

    AstrBot 把上游的响应体/头拼进了异常文本，所以只能**尽力而为**地找：
    找不到就用调用方的默认冷却值 —— 这比"因为没解析到就不退避"安全得多。
    """
    raw = str(text or "")
    low = raw.lower()
    for marker in ("retry-after", "retry_after"):
        index = low.find(marker)
        if index < 0:
            continue
        tail = raw[index + len(marker):]
        digits = ""
        for char in tail:
            if char.isdigit():
                digits += char
            elif digits:
                break
        if digits:
            try:
                return float(digits)
            except ValueError:
                return None
    return None


def describe_reason(reason: str, *, detail: str = "") -> str:
    """把原因码翻成一句**带下一步**的人话（日志/面板/邮件共用）。"""
    label = REASON_LABELS.get(str(reason or ""), str(reason or "未知原因"))
    step = REASON_NEXT_STEPS.get(str(reason or ""), "")
    text = label if not step else f"{label} —— {step}"
    if detail:
        text += f"（平台原话：{clip_detail(detail)}）"
    return text


__all__ = [
    "DETAIL_LOG_LIMIT",
    "FAILURE_REASONS",
    "REASON_BUSY",
    "REASON_CONTENT_FILTER",
    "REASON_EMPTY",
    "REASON_ERROR",
    "REASON_LABELS",
    "REASON_NEXT_STEPS",
    "REASON_NETWORK_DOWN",
    "REASON_INVALID_OUTPUT",
    "REASON_NOT_CONFIGURED",
    "REASON_OK",
    "REASON_RATE_LIMITED",
    "REASON_TIMEOUT",
    "TRIP_REASONS",
    "clip_detail",
    "describe_reason",
    "is_content_filter",
    "is_rate_limited",
    "retry_after_of",
]
