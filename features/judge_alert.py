"""**模型告警的收件人** —— 解析链、独立开关、测试发信、面板支持。

用户 2026-10-06 的原话：

> 「你没有给专门的模型超时告警通知的邮件地址。如果你走的是群内默认的告警地址的话，
>   我也没有收到过你的邮件。」

### 查证到的真相（这件事必须写下来）

* 模型健康通知走的是 :func:`features.services_feature._build_llm` 里的收件人 getter，
  而它当时只读**插件级** ``notify_email_to`` —— 那个键**根本没配**
  （``plugin_settings`` 表里没有它）；
* 用户的收件人只配在**分群**（``group_policies`` 里几个群配了邮箱）；
* ⇒ 收件人为空 ⇒ 熔断邮件走 ``if not to:`` ⇒ **只记一行 warning，一封都没发**。
  用户从头到尾**没有收到过任何模型告警邮件**，而功能看起来是"装好了的"。

### 四层回落（每一层都要能回答"是哪一层挡住的"）

    ① advanced.judge_alert_email_to   —— 专用收件人（运维告警，与违规通知是两回事）
    ② notify_email_to                —— 全局告警收件人（兼容旧配置）
    ③ 各群 notify_email_to 的并集      —— 用户实际填过的地方（去重）
    ④ 仍为空 ⇒ 启动告警 + 面板横幅（**不静默**）

⚠️ 旧代码只回一句"没有配置收件人"，运维得自己翻三处才知道卡在哪一层。
现在每一层都带 ``configured`` 标记，为空时明确指认——这是"能回答是哪一层挡住的"。

### 独立开关

``advanced.judge_alert_enable``（默认开）**不**被 ``notify_email_enable`` 连带关闭 ——
用户可能想关掉"违规告警邮件"却保留"模型坏了"的运维告警。因此发信时走
``force=True`` 旁路那个总开关（见 :mod:`infra.llm_notice` 的 ``_send``）。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.log import get_logger
from features.webui_io import json_body, json_err, json_ok, merge_payload

_log = get_logger()

#: 解析链的层名（也是面板要显示的顺序）。
LAYER_DEDICATED = "dedicated"
LAYER_GLOBAL = "global"
LAYER_GROUPS = "groups"

#: 测试告警邮件的主题/正文。与「测试邮件」（SMTP 连通性）刻意分开：
#: 那封验证的是**发送链路**，这封验证的是**模型告警的收件人解析链**。
TEST_SUBJECT = "[N-Guard] 模型告警链路测试"
TEST_BODY = (
    "这是一封 N-Guard 的**模型告警**测试邮件。\n\n"
    "收到它说明三件事同时成立：\n"
    "  1. 「模型告警收件人」这条解析链找到了收件人（下面写着是哪一层命中的）；\n"
    "  2. SMTP 与授权码是对的；\n"
    "  3. 这个收件地址真的收得进邮件。\n\n"
    "以后「某个模型连续失败被暂停使用」或「所有候选模型都失败」时，"
    "告警就发到这里。\n\n"
    "（此邮件由面板上的「发送测试告警」按钮触发，不代表任何模型出了问题。）\n"
)


def _split_emails(raw: Any) -> list[str]:
    """逗号 / 分号 / 换行分隔 → 去重保序的邮箱列表。格式可疑的项**丢弃但不报错**。

    为什么这里不抛错：配置是**人填的**，而这条链路在热路径上被调用。
    真正要"当场报错"的地方是保存配置时的校验（``_parse_recipients``）。
    """
    if not isinstance(raw, str):
        raw = str(raw or "")
    out: list[str] = []
    for token in raw.replace(";", ",").replace("\n", ",").replace("，", ",").split(","):
        addr = token.strip()
        if addr and "@" in addr and not addr.startswith("@") and not addr.endswith("@"):
            if addr not in out:
                out.append(addr)
    return out


def _str_of(settings: Any, path: str, default: str = "") -> str:
    if settings is None:
        return default
    getter = getattr(settings, "get_str", None)
    if not callable(getter):
        return default
    try:
        return str(getter(path, default) or "")
    except Exception:
        return default


def _group_recipients(services: Mapping[str, Any]) -> list[str]:
    """**各群** ``notify_email_to`` 的并集（去重保序）。

    这是用户实际填过收件人的地方 —— 所以它是最后一道真实可用的回落。
    取不到群列表 / 读某群失败时**不抛异常**：这条链路在判定热路径上。
    """
    policies = services.get("group_policies") if services else None
    if policies is None:
        return []
    layer = getattr(policies, "layer", None)
    groups = getattr(layer, "groups", None)
    refs: list[str] = []
    if callable(groups):
        try:
            refs = [str(g) for g in groups() if g]
        except Exception as exc:
            _log.warning("[N-Guard] 读群列表失败（收件人并集将不完整）：%s", type(exc).__name__)
            return []
    getter = getattr(policies, "overrides", None)
    if not callable(getter):
        return []
    out: list[str] = []
    for ref in refs:
        try:
            raw = str(dict(getter(ref)).get("notify_email_to") or "")
        except Exception:
            continue
        for addr in _split_emails(raw):
            if addr not in out:
                out.append(addr)
    return out


def resolve_recipients(services: Mapping[str, Any]) -> dict[str, Any]:
    """按四层回落解析模型告警收件人。**永不抛异常**（它在判定热路径上被调用）。

    返回::

        {
          "enabled": bool,          # judge_alert_enable
          "recipients": [...],      # 最终收件人（保序去重）
          "raw": "a@x,b@y",         # 直接喂给通知器的形态
          "source": "dedicated" | "global" | "groups" | "",
          "blocked_by": "disabled" | "none_configured" | "",
          "chain": [ {layer,label,key,values,configured,used}, ... ],
          "detail": "人话解释（面板横幅直接用）",
        }
    """
    settings = services.get("settings") if services else None
    enabled = True
    if settings is not None:
        try:
            enabled = bool(settings.get_bool(keys.ADV_JUDGE_ALERT_ENABLE, True))
        except Exception:
            enabled = True

    dedicated = _split_emails(_str_of(settings, keys.ADV_JUDGE_ALERT_EMAIL_TO, ""))
    glob = _split_emails(_str_of(settings, keys.NOTIFY_EMAIL_TO, ""))
    groups = _group_recipients(services)

    #: ⚠️ 「各群收件人」**默认不参与回落**（2026-10-07 事故后改，见 keys 里的说明）。
    #:
    #: 原因不是"技术上不对"，而是**授权范围**问题：那些人是按"本群违规提醒"
    #: 留的邮箱，把它当成"机器人运维告警"的目标，等于替用户做主扩大了用途。
    #: 而且这条默认回落**真的导致过一封测试邮件发给真实的人** ——
    #: 用户明令禁止用生产环境数据测试。
    #:
    #: ⇒ 现在必须**显式打开** ``judge_alert_use_group_recipients`` 才会用它；
    #:   关闭时该层仍然出现在 ``chain`` 里（面板要能看见"这里有一批可用的人、
    #:   但当前没被使用"），只是**不参与选择** —— 可见但不误用。
    use_groups = False
    if settings is not None:
        try:
            use_groups = bool(
                settings.get_bool(keys.ADV_JUDGE_ALERT_USE_GROUP_RECIPIENTS, False)
            )
        except Exception:
            use_groups = False

    chain = [
        {
            "layer": LAYER_DEDICATED, "label": "模型告警专用收件人",
            "key": keys.ADV_JUDGE_ALERT_EMAIL_TO, "values": dedicated,
            "configured": bool(dedicated), "used": False,
        },
        {
            "layer": LAYER_GLOBAL, "label": "全局告警收件人",
            "key": keys.NOTIFY_EMAIL_TO, "values": glob,
            "configured": bool(glob), "used": False,
        },
        {
            "layer": LAYER_GROUPS, "label": "各群收件人（并集）",
            "key": "group_policies.notify_email_to", "values": groups,
            #: ``available`` = 这层"有没有人"；``configured`` = 这层"本轮算不算数"。
            #: 两者分开，面板才能说清"有 N 个人可用，但你没打开开关，所以没用他们"。
            "available": bool(groups),
            "opt_in": keys.ADV_JUDGE_ALERT_USE_GROUP_RECIPIENTS,
            "configured": bool(groups) and use_groups,
            "used": False,
        },
    ]

    recipients: list[str] = []
    source = ""
    for row in chain:
        if row["configured"]:
            recipients = list(row["values"])
            source = str(row["layer"])
            row["used"] = True
            break

    if not enabled:
        blocked_by = "disabled"
        detail = (
            "「模型告警」开关（advanced.judge_alert_enable）是**关闭**的 —— "
            "模型超时 / 熔断不会发邮件。要恢复告警，把它打开。"
        )
    elif recipients:
        blocked_by = ""
        label = next(r["label"] for r in chain if r["layer"] == source)
        detail = f"模型告警将发送到：{'、'.join(recipients)}（来自「{label}」）"
    else:
        blocked_by = "none_configured"
        detail = (
            "**没有任何一层配了收件人**，模型坏了不会有人收到邮件。"
            "请填「设置 → 邮件通知 → 高级 → 模型告警收件人」（推荐，专用）；"
            "或填「邮件通知」的全局收件人。"
        )
        #: ⚠️ 如果"各群收件人"里有人、但开关没开，**必须说清这一点** ——
        #: 否则用户会以为"我明明在某群填过邮箱，怎么还说没人"。
        #: 这正是"配了却不生效、且看不出原因"的形态，本项目明令禁止。
        if groups and not use_groups:
            detail += (
                f"（注：各群收件人里有 {len(groups)} 个地址，但**默认不使用** —— "
                "它们是按「本群违规提醒」留的，拿去发运维告警属于扩大用途。"
                "确实想用的话，请显式打开「模型告警使用各群收件人」。）"
            )

    return {
        "enabled": enabled,
        "recipients": recipients,
        "raw": ",".join(recipients),
        "source": source,
        "blocked_by": blocked_by,
        "chain": chain,
        "detail": detail,
    }


async def send_test_alert(services: Mapping[str, Any], to: str = "") -> dict[str, Any]:
    """真发一封**模型告警**测试邮件。**如实回报结果**（成功/失败 + 原因）。

    为什么必须有这个按钮：用户"从没收到过邮件"说明他**无法验证链路**。
    配了不等于通 —— 这个按钮把"配了但不知道通不通"变成"看得见"。
    """
    resolved = resolve_recipients(services)
    target = str(to or "").strip()
    if target:
        # 用户临时指定了收件人：只影响本次测试，不改配置。
        recipients = _split_emails(target)
        source = "手动指定"
        blocked = "" if recipients else "invalid_address"
    else:
        recipients = list(resolved["recipients"])
        source = resolved["source"]
        blocked = str(resolved["blocked_by"])

    if blocked == "disabled":
        return {"ok": False, "code": "disabled", "detail": resolved["detail"], "to": "",
                "source": source, "chain": resolved["chain"]}
    if not recipients:
        return {"ok": False, "code": "no_recipient", "detail": resolved["detail"],
                "to": "", "source": source, "chain": resolved["chain"]}

    notifier = services.get("notifier") if services else None
    if notifier is None:
        return {"ok": False, "code": "unavailable", "detail": "邮件通知器未装配",
                "to": "", "source": source, "chain": resolved["chain"]}

    body = TEST_BODY + f"\n本次收件人来自：{source or '（未知）'}\n"
    to_field = ",".join(recipients)
    try:
        result = await _send_alert(notifier, TEST_SUBJECT, body, to_field)
    except Exception as exc:                     # noqa: BLE001
        return {"ok": False, "code": type(exc).__name__, "detail": "发送时抛异常",
                "to": to_field, "source": source, "chain": resolved["chain"]}
    return {
        "ok": bool(getattr(result, "ok", False)),
        "code": str(getattr(result, "code", "") or ""),
        "detail": str(getattr(result, "detail", "") or ""),
        "to": to_field,
        "source": source,
        "chain": resolved["chain"],
    }


async def _send_alert(notifier: Any, subject: str, body: str, to: str) -> Any:
    """带 ``force=True`` 发信（旁路违规邮件总开关，见模块文档）；老实现退回旧签名。"""
    try:
        return await notifier.send_mail(subject=subject, body=body, to=to, force=True)
    except TypeError:
        return await notifier.send_mail(subject=subject, body=body, to=to)


def alert_status(services: Mapping[str, Any]) -> dict[str, Any]:
    """面板「模型告警」区块的全部数据（只读，永不抛异常）。"""
    return resolve_recipients(services)


def build_judge_alert_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """面板后端路由：``GET notify/judge_alert`` 与 ``POST notify/judge_test``。"""

    async def judge_alert(**_kw: Any) -> Any:
        try:
            return json_ok(alert_status(services))
        except Exception as exc:                 # noqa: BLE001
            return json_err(f"读取模型告警收件人失败：{type(exc).__name__}")

    async def judge_test(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        try:
            return json_ok(await send_test_alert(services, str(data.get("to") or "")))
        except Exception as exc:                 # noqa: BLE001
            return json_err(f"测试告警发送失败：{type(exc).__name__}")

    return {"notify/judge_alert": judge_alert, "notify/judge_test": judge_test}


__all__ = [
    "LAYER_DEDICATED",
    "LAYER_GLOBAL",
    "LAYER_GROUPS",
    "TEST_BODY",
    "TEST_SUBJECT",
    "alert_status",
    "build_judge_alert_handlers",
    "resolve_recipients",
    "send_test_alert",
]
