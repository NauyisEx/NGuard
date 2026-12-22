"""「操作台」的**操作清单** —— 声明式单一来源。

用户 2026-10-05 的要求：

> 「我现在还缺一个东西，就是机器人本来是能发言，管理权限是独立的，
>   我现在缺一个直接的Web管理面板，方便我直接操控机器人进行支持的所有操作。」

背景：这些能力**早就实现并接通平台了**（``core/ports.PlatformPort`` 的
``send_group`` / ``recall`` / ``mute`` / ``group_profile``，``CAPABILITIES`` 全为 True），
但触发它们只有两条路 —— **群内命令**与**自动处置**。面板上 12 个页签
全是"配置 + 查看"，**0 个操作入口**。这个模块补的就是那一层。

为什么清单要单独一个文件
------------------------
它有**两个消费者**：后端的执行层（按 ``op_id`` 找实现）与前端的操作台页
（按分组画出表单）。两边各写一份必然漂移 —— 表现为"面板上有个按钮，
点下去后端不认识"。所以只在这里定义一次。

展示文字按任务组织。``limits`` 提供简短的前置条件与操作后果，
``notes`` 和参数 ``hint`` 提供可按需查看的填写方法、平台说明与背景。

⚠️ 但**写进 limits 的每一条也必须是真的**（2026-10-06 的教训）。
本文件原先写着"消息超 2 分钟撤不回"，真机实测却证明平台**没有**执行那个时限
（150 秒、5702 秒的消息都撤成功了）⇒ 一条**没验证过的**限制比不写更糟：
它会让用户根本不去试。**拿文档当事实**在这里的代价是"一个本来能做到的功能被自己禁掉"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

#: 「平台明确做不到的事」的数据在独立模块里（加 Markdown 操作后本文件越过 400 行
#: 预算，按纪律拆分）——这里**原样再导出**，调用方仍可 ``from webui_ops_catalog import
#: UNAVAILABLE``。拆的是**纯数据**、不依赖本模块的类型，因此没有导入环。
from features.webui_ops_unavailable import UNAVAILABLE  # noqa: F401

# -- 风险等级（决定要不要二次确认）------------------------------------------

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"

RISK_LABELS: dict[str, str] = {
    RISK_LOW: "低风险",
    RISK_MEDIUM: "中风险",
    RISK_HIGH: "高风险",
}

# -- 参数类型 ---------------------------------------------------------------

KIND_TEXT = "text"
KIND_LONG = "long"
KIND_INT = "int"

# -- 取值校验器（**由清单声明**）---------------------------------------------
#
# ⚠️ 为什么校验器要写在清单里，而不是让 ``params_of`` 按参数名猜
# ---------------------------------------------------------------------------
# 2026-10-05 的真事故：``params_of`` 原先用**名字后缀**判断类型 ——
# ``spec.name.endswith("_ref")`` ⇒ ``quote_ref`` 被当成「群/成员 openid」，
# 交给只认 ``[A-Za-z0-9_-]`` 的 ``clean_ref`` ⇒
# **REFIDX（含 ``+`` ``/``）与 ROBOT1.0（含 ``.`` ``!``）全被清成空串**，
# 而函数照常返回、操作照常"成功"。用户看到的是
# 「引用怎么填都不生效」，我查了**整整三轮**才发现值是在这里没的。
#
# 这是"不同类的标识复用同一套白名单"的**第五种形态**
# （前四次：群/成员 openid、`message_id`、模型 id、引用 id）。
# 按名字猜 == 换一种方式复用。⇒ 改成**清单里显式声明**，
# 并由静态检查守着"声明必须存在"，杜绝"猜"这条路。
CLEAN_TEXT = "text"              #: 自由文本（剥控制字符 + 截断）
CLEAN_ID_REF = "ref"             #: 群/成员 openid（``[A-Za-z0-9_-]{1,64}``）
CLEAN_MESSAGE_ID = "message_id"  #: 平台消息 ID（``ROBOT1.0_…``，含 ``.`` ``!``）
#: **用户在面板里手打/粘贴的标识** —— 长 ID、序号 ``1``、记录号 ``#2926``、
#: 甚至"填错了字段"的值，全归它。
#:
#: 为什么单独有这么一个"看起来很松"的校验器（2026-10-05 第二次修）
#: ----------------------------------------------------------------
#: 因为**这里清空的值，下一步会被报成"你没填"**。
#: 用户在「引用哪条消息」填 ``1``（我们自己在界面上教的填法），
#: 或在老界面里把 ``REFIDX_…`` 填进「被动回复的消息 ID」（那个格子的旧标签
#: 就叫「引用回复的消息 ID」）—— 这些**都是合理的输入**，只是"还没解析"。
#: 一旦在这里按"我以为它该长什么样"清空，执行层就再也看不到它了：
#:   * 短句柄解析分支**永不执行**（``1`` 被当成可引用 ID 直接发给平台）；
#:   * 「填错字段自动纠正」也**永不执行**。
#: 表现依旧是"填了却不引用"——**和第一轮一模一样**。
#:
#: ⇒ 分工：**这个校验器只负责"去控制字符 + 限长"，不判断格式**；
#: 格式与语义一律交给执行层（``features.webui_ops_actions``），
#: 因为**只有那里能给出带下一步的错误**。
CLEAN_USER_TOKEN = "user_token"


@dataclass(frozen=True)
class OpParam:
    """一个操作参数。前端据此画控件，后端据此做校验（**同一份定义**）。"""

    name: str
    label: str
    kind: str = KIND_TEXT
    required: bool = True
    hint: str = ""
    default: str = ""
    minimum: int = 0
    maximum: int = 0
    #: 取值校验器（见上方 ``CLEAN_*``）。**必须显式声明** ——
    #: 绝不要退回"按名字猜类型"，那正是 2026-10-05 那场事故的成因。
    clean: str = CLEAN_TEXT

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "label": self.label, "kind": self.kind,
            "required": self.required, "hint": self.hint, "default": self.default,
            "min": self.minimum, "max": self.maximum,
            #: 一并对前端公开：排查"面板传了什么、后端怎么处理"时用得上。
            "clean": self.clean,
        }


@dataclass(frozen=True)
class Operation:
    """一个可执行的操作。"""

    op_id: str
    group: str
    title: str
    summary: str
    risk: str
    params: tuple[OpParam, ...] = ()
    #: 是否必须二次确认。判据是"**能不能撤销**"，不是"看起来危不危险"：
    #: 发到群里的消息收不回、禁言影响他人 —— 要确认；
    #: 查资料 / 重新判定（不改任何状态）不需要 —— 过严的确认会让人绕过它。
    #: ⚠️ 别再拿"超 2 分钟撤不回"当理由：那个时限平台并没执行（见模块开头）。
    need_confirm: bool = False
    #: 卡片常驻的简短前置条件与操作后果。
    limits: tuple[str, ...] = ()
    #: 参数用法、平台细节与背景说明，默认收在帮助中。
    notes: tuple[str, ...] = ()
    #: 是否支持对该群之外执行（批量）。批量会受平台频控，见 view 里的节流。
    batchable: bool = True
    #: 确认方式。``target`` 要求用户输入由后端根据目标生成的精确短语。
    confirm_mode: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id, "group": self.group, "title": self.title,
            "summary": self.summary, "risk": self.risk,
            "risk_label": RISK_LABELS.get(self.risk, self.risk),
            "need_confirm": self.need_confirm,
            "params": [p.as_dict() for p in self.params],
            "limits": list(self.limits),
            #: 背景说明（前端折叠显示）。与 ``limits`` 分开序列化 ——
            #: 前端据此决定"常驻"还是"收进折叠菜单"。
            "notes": list(self.notes),
            "batchable": self.batchable,
            "confirm_mode": self.confirm_mode,
        }


# -- 分组（前端按这个顺序渲染）----------------------------------------------

GROUP_SEND = "消息发送"
GROUP_MODERATE = "消息处置"
GROUP_INSPECT = "状态查询"
OP_GROUPS: tuple[str, ...] = (GROUP_SEND, GROUP_MODERATE, GROUP_INSPECT)


# -- 操作清单 ---------------------------------------------------------------

OPERATIONS: tuple[Operation, ...] = (
    Operation(
        op_id="send_message",
        group=GROUP_SEND,
        title="发送文字消息",
        summary="以机器人身份向所选群发送文字。",
        risk=RISK_HIGH,
        need_confirm=True,
        params=(
            OpParam("text", "消息正文", KIND_LONG,
                    hint="最多发送前 4000 字。"),
            #: ⚠️ label / hint 都是**后端下发**的 —— 这一点很关键：
            #: 即使浏览器还在跑缓存里的旧前端（下拉框、一键按钮那些新控件都没有），
            #: 这两行文字**也会是新的**。所以指引必须能在"只有一个纯文本框"的
            #: 旧界面上照做（2026-10-05：用户连报三次，最后发现他看到的界面里
            #: 我加的那些入口**根本不存在**）。
            OpParam("quote_ref", "引用消息", KIND_TEXT,
                    clean=CLEAN_USER_TOKEN, required=False,
                    hint="选择原始记录中的消息，发送时显示引用气泡。手动输入支持完整引用 ID、"
                         "序号（1 为本群最近一条）或记录号（如 #2926）。"),
            #: ⚠️ 这里也必须是**宽松**校验器，不能用 ``CLEAN_MESSAGE_ID``：
            #: 老界面上这个格子的标签写着「引用回复的消息 ID」，用户把
            #: ``REFIDX_…`` 填进这里**完全合理**，而 ``clean_message_id`` 会
            #: 当场把它清空（REFIDX 含 ``+`` ``/``）—— 于是 ``do_send`` 里那条
            #: 「填错字段自动纠正」的分支**永远看不到这个值**，容错等于没做。
            #: 又一处"上游先清掉、下游就再也救不回来"。
            #: 严格的格式校验放在 ``do_send``：那里能说清"填错了哪个格子"。
            OpParam("reply_to", "被动回复凭据", KIND_TEXT,
                    clean=CLEAN_USER_TOKEN, required=False,
                    hint="可填写 5 分钟内的 ROBOT1.0_… 消息 ID，用于被动回复。"
                         "选择近期引用消息时会自动带入，可留空。"),
        ),
        limits=(
            "消息会发送到群内，发出后无法编辑。",
            "正文超过 4000 字时，仅发送前 4000 字。",
        ),
        notes=(
            "主动发送需要机器人在群内，且该群开启「允许主动发送」。群主可在 QQ 客户端调整。",
            "引用消息用于显示引用气泡。被动回复凭据用于消息发送额度，仅填写凭据不会产生引用。"
            "需要 @ 成员时使用 Markdown 消息。",
            "被动回复凭据在 5 分钟内有效，每条消息最多回复 5 次。重复的 msg_id + msg_seq 会被平台拒绝。",
            "发送频控为机器人每分钟 60 条、单群每分钟 20 条、单群每日 1000 条。平台返回决定实际可用额度。",
            "可以从「原始记录」直接发起引用回复。引用较早消息时，是否显示引用以 QQ 实际呈现为准。",
        ),
    ),
    Operation(
        op_id="send_markdown",
        group=GROUP_SEND,
        title="发送 Markdown 消息",
        summary="发送含排版、图片或按钮的群消息。",
        risk=RISK_HIGH,
        need_confirm=True,
        params=(
            #: ⚠️ 只有一个框（2026-10-08 用户要求「别分两个框、我直接填原始 Markdown」）。
            #: hint 是**后端下发**的 ⇒ 旧前端也能看到这段模板，所以模板必须能照抄。
            OpParam("text", "Markdown 正文", KIND_LONG,
                    hint="粘贴 Markdown 原文。图片使用 ![说明](https://…/a.png)。"
                         "按钮放在一个 buttons 围栏块中，每行「文案 | /指令」或「文案 | https://链接」，"
                         "按钮文字最多 10 字。"),
            OpParam("mention_ref", "提及成员（可多选）", KIND_TEXT,
                    #: 多个 openid 可能超过单个令牌长度。保留为文本，由动作层逐个校验。
                    clean=CLEAN_TEXT, required=False,
                    hint="可在正文开头提及多名成员。下拉候选来自本群发言记录，也可手动填写成员 openid，"
                         "多个标识请一行一个或用逗号分隔。",
                    ),
            OpParam("reply_to", "被动回复凭据", KIND_TEXT,
                    clean=CLEAN_USER_TOKEN, required=False,
                    hint="填写 5 分钟内的 ROBOT1.0_… 消息 ID，可留空。"),
        ),
        limits=(
            "消息会发送到群内，发出后无法编辑。",
            "正文超过 4000 字时，仅发送前 4000 字。",
        ),
        notes=(
            "图片与按钮均写在正文中。插件将按钮拆成独立键盘，不能穿插在正文中间，最终位置由平台决定。",
            "按钮只允许一个 buttons 围栏块，多个、未闭合或空块会拒绝发送。支持指令(type=2)和跳转(type=0)，回调按钮需要另建回调服务。",
            "普通代码围栏按原文交给平台渲染。buttons 围栏由插件解析为按钮。",
            "Markdown 与纯文本 content 字段互斥。图片内嵌在 Markdown 中，插件会补充真实尺寸，取图失败时拒绝发送。",
            "平台拒绝 Markdown 时，无图片消息可降级为纯文本。平台拒绝按钮时可去掉按钮发送正文。执行结果会显示降级原因。含图片时保留失败结果。",
            "图片地址需要在发送时公网可达。带时效凭据的 CDN 链接过期后会失效，长期使用应配置稳定图源。",
            "提及成员会加在正文开头并占用字数，受 Markdown 正文字数上限约束。下拉候选来自本群发言记录，"
            "手动填写不要求成员已经出现在本地名录中。",
            "主动发送需群内允许。频控同文字消息，被动回复凭据有效期为 5 分钟。字数上限及发送权限以平台返回为准。",
        ),
    ),
    Operation(
        op_id="recall_message",
        group=GROUP_MODERATE,
        title="撤回消息",
        summary="撤回指定消息。",
        risk=RISK_HIGH,
        need_confirm=True,
        params=(
            OpParam("message_id", "消息 ID", KIND_TEXT, clean=CLEAN_MESSAGE_ID,
                    hint="从原始记录复制完整消息 ID，也可直接使用记录行的撤回按钮。"),
            OpParam("age_seconds", "消息时长（秒）", KIND_INT,
                    required=False,
                    hint="可留空。用于平台结果参考，是否可撤回由平台决定。",
                    minimum=0, maximum=86400),
        ),
        limits=(
            "需要机器人具有该消息的撤回权限。",
            "确认后将从群内撤回该消息。",
        ),
        notes=(
            "可在原始记录中直接撤回，系统会带入完整消息 ID 和时长。",
            "平台文档与历史实测的撤回时限存在差异。插件会提交请求，以平台返回为准。撤回失败时消息仍保留在群内。",
        ),
    ),
    Operation(
        op_id="mute_member",
        group=GROUP_MODERATE,
        title="成员禁言",
        summary="设置或解除所选成员的禁言。",
        risk=RISK_HIGH,
        need_confirm=True,
        params=(
            OpParam("member_ref", "成员标识", KIND_TEXT, clean=CLEAN_ID_REF,
                    hint="可从「群成员」页复制完整标识。"),
            OpParam("minutes", "禁言时长（分钟）", KIND_INT,
                    hint="0 为解除禁言，最长 43200 分钟（30 天）。",
                    default="10", minimum=0, maximum=43200),
        ),
        limits=(
            "需要群管理员权限，仅可操作普通成员。",
            "填 0 解除禁言，最长 30 天。",
        ),
        notes=(
            "平台权限决定操作是否成功，群主、管理员与机器人自身受平台保护。失败时显示原始原因。",
            "已在禁言中的成员使用 update 更新时长，新禁言使用 add，解除使用 del。无法查询当前状态时使用 add 提交。",
            "输入时长会按平台上限约束。解除禁言也会改变成员状态，因此需要确认。",
        ),
    ),
    Operation(
        op_id="remove_member",
        group=GROUP_MODERATE,
        title="移除群成员",
        summary="将一个成员移出所选群。",
        risk=RISK_HIGH,
        need_confirm=True,
        batchable=False,
        confirm_mode="target",
        params=(
            OpParam(
                "member_ref", "成员", KIND_TEXT, clean=CLEAN_ID_REF,
                hint="从下拉列表选择本群已记录的成员。列表来自机器人见过的发言成员，"
                     "显示昵称、角色和发言次数。也可以从「原始记录」复制通过 @ 获取到的成员标识后手动粘贴。",
            ),
        ),
        limits=(
            "这是不可逆的群管理操作，执行后成员会被移出群。",
            "一次只能移除一个成员，必须输入页面显示的精确确认短语。",
            "需要机器人拥有群管理员权限，并且 QQ 应用已获得该接口的使用资格。",
        ),
        notes=(
            "候选列表不是 QQ 全量群成员名册。未被机器人见过的成员不会出现在下拉中，"
            "但可以在群内 @ 目标成员后，从「原始记录」复制成员标识并手动填写。",
            "QQ 开放平台接口本身是批量接口，操作台刻意只提交一个成员，"
            "避免把多成员误删能力暴露给控制台。",
            "平台可能要求机器人是群管理员，且应用处于接口白名单或内邀范围。"
            "平台拒绝时会原样显示结果码和原因。",
        ),
    ),
    Operation(
        op_id="mute_state",
        group=GROUP_INSPECT,
        title="群禁言状态",
        summary="查看全员禁言模式、禁言成员及到期时间。",
        risk=RISK_LOW,
        params=(),
        limits=(
            "需要群管理员权限及平台接口权限。",
        ),
        notes=(
            "名单仅包含当前仍在禁言中的成员。已过期的禁言记录由平台移出列表。",
            "查询失败时显示平台原因，可据此检查机器人角色或接口开通状态。",
        ),
    ),
    Operation(
        op_id="group_profile",
        group=GROUP_INSPECT,
        title="群与机器人状态",
        summary="查看群资料、消息接收设置和机器人权限。",
        risk=RISK_LOW,
        params=(),
        limits=(
            "部分资料与权限字段需要平台开通。",
        ),
        notes=(
            "未开通的接口可能返回 not_enabled，结果中会显示未取得状态。",
            "接收设置为 only_mention 时，机器人仅收到 @ 自己的消息，群内审核范围受此影响。",
        ),
    ),
    # ─────────────────────────────────────────────────────────────────────
    # ⚠️ 这里**原先**是 ``op_id="recheck_text"``（「重新送审一段文字」）。
    #
    # **为什么删**（2026-10-16 用户诉求④）：它与面板「**测试**」页
    #   **同源、功能重复** —— 两者最终都调 ``features.selftest_feature.run_selftest``，
    #   只是「测试」页把送审材料摊得更全（system 提示词 / 模型原始回复 / 逐条规则）。
    #   两个入口做同一件事，只会让人问"到底该用哪个"。
    #
    # **能力去哪了（没丢）**：「测试」页（``selftest`` 路由 + ``selftest`` 标签）
    #   保留完整能力，并且**多出**上述材料。所以这是"并入"，不是"砍掉"。
    #
    # 卡片由**本目录驱动**生成 ⇒ 删掉这一条，操作台上的卡片自然消失
    #   （**不需要动前端 ``app.js``**）。
    #
    # 旧前端（浏览器缓存里的 app.js）仍可能提交 ``op_id="recheck_text"`` ——
    #   ``features.webui_ops_actions.DISPATCH`` 里保留了**拒发闸**：不执行、只指路。
    # ─────────────────────────────────────────────────────────────────────
)

OP_BY_ID: Mapping[str, Operation] = {op.op_id: op for op in OPERATIONS}


# -- 平台**明确做不到**的操作 --------------------------------------------------
# 数据见 ``features.webui_ops_unavailable``（本模块顶部已再导出 ``UNAVAILABLE``）。


def operations_as_dicts() -> list[dict[str, Any]]:
    """给面板的操作清单（前端据此画表单）。"""
    return [op.as_dict() for op in OPERATIONS]


__all__ = [
    "GROUP_INSPECT", "GROUP_MODERATE", "GROUP_SEND",
    "KIND_INT", "KIND_LONG", "KIND_TEXT",
    "OPERATIONS", "OP_BY_ID", "OP_GROUPS",
    "RISK_HIGH", "RISK_LABELS", "RISK_LOW", "RISK_MEDIUM",
    "Operation", "OpParam", "UNAVAILABLE",
    "operations_as_dicts",
]
