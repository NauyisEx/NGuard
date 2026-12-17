"""邮件通知的**面板支持** —— 状态回显 + 测试发信。

从 ``webui_views.py`` / ``webui_feature.py`` 拆出（那两支都超了行数上限）。
这里的边界是「**一件事**」：把"邮件到底通不通"这件事在面板上讲清楚。

两条硬约束：

1. **绝不回显密码** —— 只回答"设了没有"；
2. 收件人是**按群配置**的，所以必须把每个群的收件人一并列出来 ——
   只看全局那一栏会以为"配好了"，实际某个群根本没有收件人。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys

TEST_SUBJECT = "[N-Guard] 测试邮件"
TEST_BODY = (
    "这是一封来自 N-Guard 的测试邮件。\n\n"
    "收到它就说明 SMTP 配置是通的：违规告警会按「每个群配置里的收件人」"
    "发到对应的人手里。\n\n"
    "（此邮件由面板上的「发送测试邮件」按钮触发，不代表检测到违规。）"
)


def _service(services: Mapping[str, Any], name: str) -> Any:
    """取服务（未装配时返回 None，由调用方决定怎么降级）。

    ⚠️ 从 ``webui_views.py`` 搬过来时必须带上它 —— 漏了会在真机上变成
    ``NameError``（页面显示"读取通知配置失败"，而单测因为没覆盖这个视图而全绿）。
    """
    return services.get(name)


async def build_notify_status(services: Mapping[str, Any]) -> dict[str, Any]:
    """邮件通知的**当前状态**（给面板看，顺便当作配置指引）。

    两条硬约束：

    1. **绝不回显密码** —— 只回答"设了没有"；
    2. 每个群的收件人一并列出，因为收件人是**按群配置**的 ——
       光看全局那一栏会以为"配好了"，实际某个群根本没有收件人。
    """
    settings = _service(services, "settings")
    groups: list[dict[str, Any]] = []

    policies = _service(services, "group_policies")
    bindings = _service(services, "bindings")
    records = []
    if bindings is not None:
        lister = getattr(bindings, "list_records", None)
        if callable(lister):
            try:
                records = list(await lister())
            except Exception:
                records = []
    for row in records:
        if str(row.get("status") or "") != "bound":
            continue
        group_ref = str(row.get("group_ref") or "")
        to = ""
        if policies is not None and group_ref:
            getter = getattr(policies, "overrides", None)
            if callable(getter):
                try:
                    to = str(dict(getter(group_ref)).get("notify_email_to") or "")
                except Exception:
                    to = ""
        groups.append(
            {
                "label": str(row.get("label") or ""),
                # 完整群标识（2026-10-05）：本模块原有一个本地 ``_short()`` 截断它，
                # 与 webui_view_common / webui_raw_view 各有一份实现（三份重复）。
                # 面板上的标识是用来**复制**的，截断即不可用 —— 已统一改为完整值，
                # 本地那份重复实现随之删除。
                "group_ref": str(row.get("group_ref") or ""),
                "to": to,
                "configured": bool(to.strip()),
            }
        )

    def _str(key_name: str, default: str = "") -> str:
        if settings is None:
            return default
        getter = getattr(settings, "get_str", None)
        return str(getter(key_name, default) or "") if callable(getter) else default

    def _bool(key_name: str, default: bool = False) -> bool:
        if settings is None:
            return default
        getter = getattr(settings, "get_bool", None)
        return bool(getter(key_name, default)) if callable(getter) else default

    def _int(key_name: str, default: int = 0) -> int:
        if settings is None:
            return default
        getter = getattr(settings, "get_int", None)
        return int(getter(key_name, default)) if callable(getter) else default

    host = _str(keys.NOTIFY_SMTP_HOST)
    user = _str(keys.NOTIFY_SMTP_USER)
    password = _str(keys.NOTIFY_SMTP_PASSWORD)
    sender = _str(keys.NOTIFY_MAIL_FROM) or user
    return {
        "enabled": _bool(keys.NOTIFY_EMAIL_ENABLE, False),
        "smtp": {
            "host": host,
            "port": _int(keys.NOTIFY_SMTP_PORT, 465),
            "user": user,
            # ⚠️ 只回答"设了没有"，不回显
            "password_set": bool(password),
            "tls": _bool(keys.NOTIFY_SMTP_TLS, True),
            "sender": sender,
        },
        # 邮件通道是否已经**可用**（三项齐全才算）
        "ready": bool(host and (user or sender) and password) and _bool(
            keys.NOTIFY_EMAIL_ENABLE, False
        ),
        "groups": groups,
        "groups_without_recipients": [g["label"] for g in groups if not g["configured"]],
    }




async def send_test_mail(services: Mapping[str, Any], to: str = "") -> dict[str, Any]:
    """真发一封测试邮件。**如实返回结果**，失败也给原因。

    这是整块通知功能里最有用的一个入口：SMTP 那几个参数（授权码、端口、TLS）
    错在哪一项，光看配置页看不出来，只有真发一封才知道。
    """
    notifier = services.get("notifier")
    if notifier is None:
        return {"ok": False, "code": "unavailable", "detail": "邮件通知器未装配"}

    settings = services.get("settings")
    target = str(to or "").strip()
    if not target and settings is not None:
        # 没指定就发给"发件人自己" —— 最常见的期望
        try:
            target = str(settings.get_str(keys.NOTIFY_MAIL_FROM, "") or "").strip() or str(
                settings.get_str(keys.NOTIFY_SMTP_USER, "") or ""
            ).strip()
        except Exception:
            target = ""
    if not target:
        return {"ok": False, "code": "no_recipient", "detail": "没有可用的收件地址"}

    try:
        result = await notifier.send_mail(subject=TEST_SUBJECT, body=TEST_BODY, to=target)
    except Exception as exc:
        return {"ok": False, "code": type(exc).__name__, "detail": "发送时抛异常", "to": target}
    return {
        "ok": bool(getattr(result, "ok", False)),
        "code": str(getattr(result, "code", "") or ""),
        "detail": str(getattr(result, "detail", "") or ""),
        "to": target,
    }


__all__ = ["build_notify_status", "send_test_mail"]
