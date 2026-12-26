"""从 ``msg_elements`` 里**尽力**提取「被引用消息的标识」。

为什么需要它
------------
用户想要「引用一条表情包 → 发命令把它拉黑」。QQ 开放平台**没有**按
``message_id`` 反查消息的接口（见 ``docs/PLATFORM-CAPABILITY.md``），
被引用内容只以 ``msg_elements`` 的文本片段到达。本插件的引用路径靠一份
只存哈希的「最近带图消息」缓存（``features/recent_images.py``）反查 ——
它需要一个「被引用消息 id」当键。本模块就负责**尽力**从引用元素里把它抠出来。

为什么是独立文件
----------------
``core/collect.py`` 已贴着 400 行预算上限（原函数已占绝大部分），
按项目纪律「逻辑膨胀要拆分，不抬预算」，把这块**独立职责**（提取被引用
消息标识 + 白名单校验）拆到本模块，而不是继续往 collect.py 里塞。

安全前提（这是本模块存在的唯一理由）
------------------------------------
这个值来自平台事件，是**不可信输入**，且会被直接当作本地缓存的**查找键**。
因此必须过白名单；**其余（含空格、路径穿越、``<script>``、超长填充、
非字符串）一律当作"取不到"**。不校验就等于把任意字符串放进查找路径。

⚠️ 白名单**按实测**，不是按印象（2026-10-05 修）
------------------------------------------------
原先把白名单写成 ``[A-Za-z0-9_\\-]{1,64}`` —— 那对**真实值**是**全拒**的：
运行库 1553 条真实记录里，引用元素带的 ``msg_idx`` 形如
``REFIDX_`` 后接 base64 风格串（含 ``+`` 与 ``/``），

    实测**长度恰好 135**、字符集是 ``A-Za-z0-9 + / _``。
    （此处不给真值示例 —— 真值属于运行数据；形态与长度已足够写出校验。）
⇒ 这个功能**从来没取到过 id**。这是本项目第四次踩"不同类的值复用同一套白名单"
（前三次：群/成员 openid、``message_id``、模型 id）。**每种标识都要先取真实样本再写校验。**

识别条件同样错了一处：真实引用元素的标记是 ``message_type == 103``，
而 ``type`` / ``content_type`` / ``kind`` 三个键**一个都没有** ⇒
连"这是个引用元素"都判不出来，于是连"未通过白名单"的告警都不会打 ——
**两处叠加起来是彻底静默的**。两处都已修。

⚠️ 同一天第二次修：那条"兼容用"的短形态白名单 ``[A-Za-z0-9_-]{1,64}``
**把操作台的新功能吃掉了**（用户填的序号 ``1`` 被当成可引用 ID 原样发出）。
已删除，详见 :data:`_QUOTE_REFIDX_RE` 上方。**留一条没有任何真实样本支撑的
放行路径，等于给下一次事故留门。**

能力边界（如实说明，别拔高）
----------------------------
平台的引用元素**是否一定带可反查的标识，官方文档没有承诺**。
所以这里只做**尽力提取**：取到就用，取不到返回空串，由上层如实降级 ——
绝不假装拿到。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from core.log import get_logger

from .collect import DEFAULT_MAX_NEST_DEPTH, DEFAULT_MAX_QUOTED
from . import collect_fields

_log = get_logger()

#: 引用类元素的类型标识。元素可能是 ``dict`` 也可能是对象，平台可能把它写作
#: ``type`` / ``content_type`` / ``kind``，取值可能写作 ``reply`` / ``quote`` /
#: ``reference`` —— 逐一尝试，命中任一即视为引用元素。
_QUOTE_KIND_KEYS: tuple[str, ...] = ("type", "content_type", "kind")
_QUOTE_KIND_TOKENS: frozenset[str] = frozenset({"reply", "quote", "reference"})

#: 平台自己的消息类型取值：**103 = 引用消息**（见 ``core/collect.py`` 的说明）。
#: 实测这是真实引用元素**唯一**会带上的标记 —— ``type`` / ``kind`` 都没有。
#: 公开导出：上层用 ``message_type == MESSAGE_TYPE_QUOTE`` 判断"这条消息显示成引用"。
MESSAGE_TYPE_QUOTE = 103

#: 被引用消息标识的候选键，按优先级尝试（``msg_idx`` 是平台去重用的既有字段名）。
_QUOTE_ID_KEYS: tuple[str, ...] = (
    "msg_idx",
    "message_id",
    "msg_id",
    "messageId",
    "id",
)

#: 白名单（**按实测**）：只有一种真实形态。
#:
#: * ``REFIDX_…`` —— 平台的「可引用 ID」。实测长度 135、字符集 ``A-Za-z0-9+/_``。
#:   长度上限刻意定 **256**（实测 135）—— 卡在实测边界上，平台一加长就开始拒真值，
#:   这正是 ``message_id`` 那次踩过的坑（实测最长正好 128，上限也设 128）。
#:
#: ⚠️ 旧的短形态 ``[A-Za-z0-9_\\-]{1,64}`` **已删除**（2026-10-05 第二次修）。
#: 它当年是"兼容私有协议/其它平台"的**猜**，没有任何真实样本支撑，而代价是新的：
#: 操作台让用户"填序号 1/2/3 就能引用"，这些序号要先经过
#: :func:`clean_quote_ref` 才轮到 :func:`features.webui_ops_quote.resolve_quote_handle`
#: 去解析 —— 而短形态恰好**收下** ``1``、``2``、``99``、``abc``，
#: 于是那条解析分支**从未被执行**，``"1"`` 被当成可引用 ID 直接发给平台
#: ⇒ 平台不认、客户端不画引用气泡 ⇒ 又是用户那句"填了却不引用"。
#: 又一次"宽松白名单把不同类的值一起收下"。
#:
#: 现在的分工：
#: * **平台下发的 / 真正要发出去的**值 → 只认完整 ``REFIDX_…``（本函数）；
#: * **用户在面板里敲的**东西（长 ID / 序号 / ``#记录号``）→ 走
#:   ``clean_quote_token`` 进来、由 ``resolve_quote_handle`` **解析成完整 ID** 后
#:   再回到本函数。**没有第二种真值形态，就不要留第二条放行路径。**
_QUOTE_REFIDX_RE = re.compile(r"REFIDX_[A-Za-z0-9+/_]{1,251}")


def clean_quote_ref(value: Any) -> str:
    """校验一个「可引用 ID」；不合法返回空串。**唯一的校验入口**。

    面板手工输入、平台事件、原始 payload 三条路都走这里 ——
    重复实现必然漂移（本项目已经在 ``pick_param`` 上吃过一次）。

    **只认完整的 ``REFIDX_…``。**（旧版还额外收下 ``[A-Za-z0-9_-]{1,64}`` 的
    短形态，已于 2026-10-05 删除 —— 它让操作台的"填序号"功能彻底失效，
    详见 :data:`_QUOTE_REFIDX_RE` 上方的说明。）

    ⚠️ **"看着像 REFIDX 但残缺"必须拒**，不能"退一步用更宽的白名单收下"。
    否则 ``REFIDX_`` 这种半截值会一路发到平台、被拒或被忽略，
    用户看到的是"我填了却没引用" —— 又一处"看起来能用、实际不能用"。

    ⚠️ 反过来，**不认识的值也必须拒**（返回空串），而不是原样放行：
    这个函数的调用方会拿返回值当真值直接发给平台。
    拒了以后由**上层**去解析或报错（``do_send`` 会把面板输入交给
    ``resolve_quote_handle``，解析不了就**明确报错**）——
    "在正确的那一层拒绝，并说清下一步"，比在这里悄悄宽容一个好得多。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    # 只认**完整**的 REFIDX 形态；残缺的、以及任何其它形态一律拒。
    return text if _QUOTE_REFIDX_RE.fullmatch(text) else ""


#: 「**被引用那条**消息的标识」在 ``message_scene.ext`` 里的键名前缀。
#:
#: ★ 为什么必须有它（2026-10-12 用户实测：在群里引用一条图片消息发「群守卫撤回」，
#: 机器人回「没看到你引用了哪条消息」——**用户明明引用了**）：
#:
#: 平台在同一次事件里给了**两个不同的** ``REFIDX``：
#:
#: * ``msg_idx``     = **本条消息自己**的可引用 ID（用于"引用展示"，
#:   见 :func:`adapters.qq_content.extract_quote_ref`）—— 本条消息**一定有**；
#: * ``ref_msg_idx`` = **被引用那条**消息的可引用 ID —— 只有引用别人时才有。
#:
#: **撤回命令要的是后者**，而旧代码只从 ``msg_elements`` 的引用元素里"尽力提取"
#: （:func:`parse_quoted_message_id`）。实测（只读扫描运行库）：最近 500 条入站里
#: 引用消息 66 条，其中 **18 条（约 27%）的 ``msg_elements`` 是平台渲染好的扁平字符串**
#: （``[{"content": "…引用文本…"}]``）⇒ 旧路径**恒为空**，而且因为连"候选值"都看不见，
#: **连"未过白名单"的告警都不会打** —— 归因彻底静默，
#: 于是把"平台没给可反查标识"说成了"你没引用"。
#: **归因错误的提示比没有提示更糟**：用户会去检查自己的操作，而问题不在这儿。
#:
#: ``ref_msg_idx`` 的形态：``REFIDX_…``（常为 135 字符）或 ``TMP_…``（常为 40 字符）。
#: ⚠️ 2026-12-26 实测更正：同一消息的原消息 ``msg_idx`` 与引用事件里的 ``ref_msg_idx``
#: **不一定逐字相同**（开头一段会不同）。因此它首先是平台引用令牌，不能假设等于本地
#: ``raw_messages.quote_ref``；标识查不到时，必须用引用正文做有边界的精确回查，并且只在
#: 唯一命中时处置。``TMP_…`` 仍然不能用于反查，只能如实说明。
_REF_MSG_IDX_PREFIX = "ref_msg_idx="

#: :func:`parse_quoted_ref` 的判定结果。
QK_NONE = ""          #: 压根没有被引用消息的标识（这条消息不是引用）
QK_REFIDX = "refidx"  #: 拿到了**可反查**的标识（``REFIDX_…``）⇒ 能拿去查本地记录
QK_OPAQUE = "opaque"  #: 平台给了标识但**不可反查**（如 ``TMP_…``）⇒ 只能如实告知

#: ``ref_msg_idx`` 取值的安全上界（不做白名单放行，只防超长垃圾进日志/内存）。
_REF_RAW_MAX_LEN = 512

#: 「引用内容」在**落盘渲染**里的分隔标记（与 ``core/compose.py`` 组装送审文本时同一个）。
RENDER_QUOTED_MARKER = "[引用内容]"


def own_text_of(rendered: Any) -> str:
    """从一条消息的**落盘渲染**里取出「**它自己的**正文」。

    渲染实测形态：``<自己的正文>[换行][引用内容][换行]<它引用的那几段…>``。

    ★ 为什么需要它（2026-10-12，用户提议按内容反查"被引用那条"）：
    1. 若被引用那条**自己也是引用消息**，拿整段渲染去比**永远比不中**（尾部还挂着它引用的内容）
       ⇒ 必须先按标记切掉尾部；
    2. **开头的提及要剥掉**：库里存的是平台形态 ``<@openid> 正文``，
       而引用内容里带的是 ``@显示名 正文`` ⇒ 不剥两边对不上。
       实测这正是"按内容反查大量零命中"的头号原因（74.5% → 7.5%）。
    """
    head = str(rendered or "").split("\n" + RENDER_QUOTED_MARKER)[0]
    #: 延迟导入：``core.commands`` 会（间接）导入本模块，顶层导入会成环。
    from .commands import strip_leading_mentions

    return strip_leading_mentions(head).strip()


#: 附件在 ``rendered`` 开头的渲染标签（见 ``core.compose``）。按正文反查时两边都剥一次，
#: 否则库里是 ``[图片] 文件名``、引用里只有文件名时永远比不中。
_RENDER_ATTACH_LABEL_RE = re.compile(r"^\[(?:图片|视频|语音|文件|附件|语音转写)\]\s*(.*)$")


def _own_text_lines(text: Any) -> tuple[str, tuple[str, ...]]:
    raw = own_text_of(text or "")
    plain: list[str] = []
    attachments: list[str] = []
    for line in raw.splitlines():
        token = line.strip()
        if not token:
            continue
        match = _RENDER_ATTACH_LABEL_RE.match(token)
        if match:
            value = match.group(1).strip()
            if value:
                plain.append(value)
                attachments.append(value)
        else:
            plain.append(token)
    return "\n".join(plain).strip(), tuple(dict.fromkeys(attachments))


def normalize_own_text_for_compare(text: Any) -> str:
    """提取并归一消息自己的正文，用于内容回查的精确比较。"""
    return _own_text_lines(text)[0]


def own_text_match_keys(text: Any) -> tuple[str, ...]:
    """返回可用于精确回查的候选串。

    - 普通文字消息：只返回完整正文，绝不让单行命中整条多行消息的一部分；
    - 带渲染附件标签的消息：额外返回去掉 ``[图片]`` 等标签后的图片/文件文件名，
      因为引用事件里可能只带回文件名，而原记录里是 ``[图片] 文件名``。
    """
    full, attachments = _own_text_lines(text)
    keys: list[str] = []
    for value in (full, *attachments):
        if value and value not in keys:
            keys.append(value)
    return tuple(keys)


#: 引用渲染段里标记「消息内容」的用语（采集层渲染而成，见 ``core/collect_nested.py``）。
_RENDER_CONTENT_MARKER = "[消息内容]"


def quoted_text_from_nodes(raw_payload: Any) -> str:
    """从 ``parallel_message.msg_nodes[*].content`` 取被引用正文（**兜底来源**）。

    ★ 来源（用户 2026-10-13 指出并追问）：平台事件里这个字段**直接就是被引用那条的正文**，
    实测与我们主用的 ``msg_elements`` 那条路**指向同一件事**。

    实测（只读 200 条"全部引用"样本）唯一命中率：
    ``msg_elements``（两种形态都处理）**77.5%** ＞ 本字段 **69.5%**。
    差异原因很具体：本字段带的是 ``@显示名``（名字里可能有空格、剥不干净），
    而库里存的是 ``<@openid>`` 形态 ⇒ 那部分对不上（零命中 21.5% vs 13%）。
    ⇒ 所以它是**兜底**、不是主来源：主来源 0 命中时才试它。
    ⚠️ **不做并集**：多一个来源会带来更多"多条"（歧义），覆盖率并不因此上升。
    """
    if not isinstance(raw_payload, Mapping):
        return ""
    nodes = ((raw_payload.get("parallel_message") or {}) or {}).get("msg_nodes")
    if not isinstance(nodes, (list, tuple)):
        return ""
    for node in nodes:
        if isinstance(node, Mapping):
            text = str(node.get("content") or "")
            if text.strip():
                return own_text_of(text)
    return ""


def quoted_own_text(blocks: Any) -> str:
    """从引用渲染段（``MessageEnvelope.quoted``）里取「**被引用那条**消息的正文」。

    实测渲染形态（只读抽样）：``envelope.quoted[0]`` 是**整条引用链的多行文本**，
    自外向内固定四段：① 块头（``=== 消息 N ===``）；② 内容标记 + **被引用那条的正文**
    （← 只有这一段是我们要的）；③ 类型标记 + 关联标记（平台样板字，不含内容）；
    ④ 更深的递归块（``--- 第 N 条 ---`` 起，那是"它引用的东西"）。
    ⇒ 取**第一个**内容标记之后那一行即可；再往后都是更深一层，**不能**当目标。
    ⚠️ 这里**一律不写真实渲染样本**：渲染段里含群成员原话，抄进注释就是泄漏
    （第 ⑤ 道门禁专抓这个，2026-10-13 就抓到本函数上一版注释）。形态用文字描述，
    结构信息已足够写解析。拿不到返回空串（绝不猜）。
    送回前做与 :func:`own_text_of` **同一套**归一（切标记 + 剥开头提及），
    否则"库里存的形态"与"引用里带的形态"对不上，反查会整片失效。
    """
    for block in blocks or ():
        text = str(block or "")
        match = re.search(
            re.escape(_RENDER_CONTENT_MARKER) + r"\s*(.+?)\s*(?:\n|$)", text
        )
        if match:
            from .commands import strip_leading_mentions

            return strip_leading_mentions(match.group(1)).strip()
        #: ⚠️ **没有标记时，这一段本身就是被引用正文**（2026-10-13 用户追问逼出来的修正）：
        #: `msg_elements` 实测有**两种形态**，我第一版只认"带标记的扁平串"那一种：
        #:   · 结构化：``[{"content": "被引用正文", "message_type": 103, "msg_idx": …}]``
        #:     ⇒ content **直接就是**正文，没有 ``[消息内容]`` 标记；
        #:   · 扁平串：``[{"content": "=== 消息 1 ===\\n[消息内容] …"}]`` ⇒ 有标记。
        #: 只认后者时，**结构化那一整类（实测约 72% 的引用消息）被抽成空串**，
        #: 于是"按内容反查"整片失效，还把我对两个来源的优劣判断带偏了。
        if text.strip():
            from .commands import strip_leading_mentions

            return strip_leading_mentions(text.split("\n" + RENDER_QUOTED_MARKER)[0]).strip()
    return ""


def parse_quoted_ref(raw_payload: Any) -> tuple[str, str]:
    """从 ``message_scene.ext`` 取「**被引用那条**消息的标识」。

    返回 ``(值, 判定)``，判定见 :data:`QK_NONE` / :data:`QK_REFIDX` / :data:`QK_OPAQUE`：
    * ``QK_REFIDX`` —— 值已过 :func:`clean_quote_ref`（``REFIDX_…``），**可以**当反查键；
    * ``QK_OPAQUE`` —— 平台给了标识但不是可反查形态（``TMP_…``），**永远命中不了本地记录**
      ⇒ 上层必须**如实说明**，而不是说成"你没引用"；
    * ``QK_NONE`` —— 压根没有（这条消息不是引用）。

    ``QK_OPAQUE`` 时返回的**值**照样带出来（供日志打指纹），但**调用方不得把它当反查键**
    （本项目的纪律：不透明标识不用于任何出站/查找操作）。
    """
    if not isinstance(raw_payload, Mapping):
        return "", QK_NONE
    scene = raw_payload.get("message_scene")
    if not isinstance(scene, Mapping):
        return "", QK_NONE
    ext = scene.get("ext")
    if isinstance(ext, str):          # 平台偶尔把单元素数组压成字符串
        ext = [ext]
    if not isinstance(ext, (list, tuple)):
        return "", QK_NONE
    for item in ext:
        if not isinstance(item, str):
            continue
        if item.startswith(_REF_MSG_IDX_PREFIX):
            value = item[len(_REF_MSG_IDX_PREFIX):].strip()
            if not value or len(value) > _REF_RAW_MAX_LEN:
                return "", QK_OPAQUE      # 看见了字段但值不可用 —— 仍是"引用了"
            cleaned = clean_quote_ref(value)
            return (cleaned, QK_REFIDX) if cleaned else (value, QK_OPAQUE)
    return "", QK_NONE


def parse_quoted_message_id(
    raw: Any,
    *,
    max_items: int = DEFAULT_MAX_QUOTED,
    max_depth: int = DEFAULT_MAX_NEST_DEPTH,
) -> str:
    """尽力提取「被引用消息的标识」；取不到返回空串。

    与 :func:`core.collect.parse_msg_elements` 同源：``msg_elements`` 是递归结构，
    必须**限深、限条数、并限总访问节点数**，否则畸形输入能拖垮事件循环。

    任何异常都被吞掉并**记一条日志**后按"取不到"处理 —— 绝不外抛，
    也绝不静默丢弃（本项目「跳过必须留痕」纪律）。
    """
    budget = [max(1, int(max_items)) * (max(0, int(max_depth)) + 2)]
    rejected: list[str] = []
    try:
        found = _find_quoted_id(
            raw,
            depth=0,
            max_depth=max(0, int(max_depth)),
            budget=budget,
            rejected=rejected,
        )
    except Exception as exc:
        _log.warning(
            "[N-Guard] 提取被引用消息标识异常（按取不到处理）：%s", type(exc).__name__
        )
        return ""
    if not found and rejected:
        # 看到了候选值却没过白名单 —— 必须留痕，否则就是一次静默丢弃
        _log.warning("[N-Guard] 被引用消息标识未通过白名单校验，已丢弃：%s", rejected[0])
    return found


def _find_quoted_id(
    raw: Any,
    *,
    depth: int,
    max_depth: int,
    budget: list[int],
    rejected: list[str],
) -> str:
    """递归遍历。返回第一个命中的合法标识；否则空串。"""
    if depth > max_depth or budget[0] <= 0 or not isinstance(raw, (list, tuple)):
        return ""
    for item in raw:
        if budget[0] <= 0:
            return ""
        budget[0] -= 1
        if _is_quote_element(item):
            value = _first_id(item, rejected)
            if value:
                return value
        nested = _get(item, collect_fields.MSG_ELEMENTS)
        if nested is not None:
            found = _find_quoted_id(
                nested,
                depth=depth + 1,
                max_depth=max_depth,
                budget=budget,
                rejected=rejected,
            )
            if found:
                return found
    return ""


def _get(source: Any, key: str) -> Any:
    """从 ``Mapping`` 或对象上取值；取不到返回 ``None``。"""
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def _is_quote_element(item: Any) -> bool:
    """元素是否声明自己是引用 / 回复类。

    判据两条，任一命中即可：

    1. 平台把类型写在 ``type`` / ``content_type`` / ``kind`` 里（私有协议 / 其它形态）；
    2. **``message_type == 103``** —— 这是 QQ 开放平台**真实**引用元素的唯一标记
       （2026-10-05 按真实 payload 核实：元素形如
       ``{"content": "…正文…", "message_type": 103, "msg_idx": "REFIDX_…"}``，
       那三个键一个都没有）。少了这一条，引用元素**从未被识别过**。
    """
    for key in _QUOTE_KIND_KEYS:
        value = _get(item, key)
        if isinstance(value, str) and value.strip().lower() in _QUOTE_KIND_TOKENS:
            return True
    raw_type = _get(item, "message_type")
    if isinstance(raw_type, str) and raw_type.strip().isdigit():
        raw_type = int(raw_type.strip())
    return raw_type == MESSAGE_TYPE_QUOTE


def quote_ref_fingerprint(value: Any) -> str:
    """可引用 ID 的**指纹** —— 用来在日志/结果里"指出是哪一条"，又不回显整串。

    ⚠️ **必须是"会变的那一段"，不能用尾部**（2026-10-05 实测，v0.45.3 修）
    ------------------------------------------------------------------
    v0.45.1 为了"以后没引用时能对比"，日志里回显的是**最后 6 位**。
    实测才发现那是**完全无用的**：

    * 运行库 400 条真实 ``quote_ref``，取**最后 6 位** → 只有 **1 种取值**；
    * 取 ``REFIDX_`` 之后的**前 8 位** → **400/400 各不相同**。

    也就是说 ``REFIDX_`` 后面那一长串里，**后段是每个群/机器人固定的**，
    只有**前段**随消息变。尾部回显不但不能区分两条消息，还会**看起来像**证据
    （"尾 lYU6P8 对上了"）—— 这正是本项目反复踩的形态：
    **一个像验证、其实什么都没验证的信号，比没有更糟。**

    ⇒ 指纹 = ``REFIDX_`` 之后的前 8 个字符；不是完整可引用 ID 时返回空串
    （**不编造**：认不出就说认不出）。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not _QUOTE_REFIDX_RE.fullmatch(text):
        return ""
    return text[len("REFIDX_"):len("REFIDX_") + 8]


def _first_id(item: Any, rejected: list[str]) -> str:
    """按候选键取第一个通过白名单的标识；不合法的候选记进 ``rejected``。"""
    for key in _QUOTE_ID_KEYS:
        value = _get(item, key)
        if value is None:
            continue
        if isinstance(value, str):
            if not value:
                continue
            cleaned = clean_quote_ref(value)
            if cleaned:
                return cleaned
            # 到这里就是"看见了候选值但没过白名单" —— 必须留痕（见 parse_quoted_message_id）。
            rejected.append(f"{key}={value[:32]!r}")
        else:
            rejected.append(f"{key}({type(value).__name__})")
    return ""


__all__ = [
    "MESSAGE_TYPE_QUOTE",
    "QK_NONE",
    "QK_OPAQUE",
    "QK_REFIDX",
    "RENDER_QUOTED_MARKER",
    "clean_quote_ref",
    "normalize_own_text_for_compare",
    "own_text_match_keys",
    "own_text_of",
    "parse_quoted_message_id",
    "parse_quoted_ref",
    "quoted_own_text",
    "quoted_text_from_nodes",
    "quote_ref_fingerprint",
]
