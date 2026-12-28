"""面板「操作台 → 模型健康」—— 让人看得见"哪个模型被停用了"。

用户 2026-10-05 的要求：

> 「但如果当某种模型连续超时次数超过一定值时，就暂时弃用这个模型，并且邮件通知。」

邮件是**事后**的；这里解决的是**当场**：模型被停用的这段时间里，
管理员得能看见"停的是哪一个、还剩多久、连续失败了几次"，
以及一个"我现在就要用它"的手动恢复入口。

### 三条如实说明（都写在返回值里，让页面照原样展示）

1. **状态是内存态，重启即清零。** 刻意不落库 —— 落库会让"上次重启前的
   失败次数"参与本次的熔断判断，那不是用户要的语义（他说的是一段时间内的
   连续失败）。所以页面必须说清"重启后这里是空的"，否则会被当成坏掉。
2. **只有被调用过的模型才会出现在这里。** 一次性列全 AstrBot 里的所有模型
   会产生误导（"这个模型很健康"其实只是"从没被用过"）。页面要写清楚。
3. **熔断器存在但降级链没配** 是一种真实且重要的状态：模型坏了就没人接手，
   语义判定会直接变成「未判定」。这时要给一句可操作的话（去配降级链），
   而不是只丢一个"已停用"。

### 为什么单独一个模块

``webui_ops_view.py`` 已 320+ 行（400 行是兜底预算），而"模型健康"与
"操控机器人"是两件事：前者读的是本进程的内存状态，后者要打平台接口。
放一起会让"改平台参数校验"也必须回归模型健康那部分。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from features.webui_ops_platform import service_of
from infra.llm_reasons import REASON_LABELS

#: 熔断状态的固定说明。**原样传给前端**（与「群成员」页的 NOTICE 同一做法：
#: 边界写在页面上，不藏在文档里）。
NOTICE = (
    "这里列的是**被调用过的**判定模型的健康状态，数据在内存里 —— "
    "**AstrBot 重启后归零**。"
    "从未被调用过的模型不会出现（不是「它很健康」，是「还没用过它」）。"
    "某个模型连续失败到设定次数会被**暂时停用**，期间自动改用降级链里的下一个；"
    "到期自动恢复，也可在这里手动恢复。"
    "「判定提示词被平台内容过滤拒绝」**不算**模型不健康（模型是好的），"
    "它只记录原因、不会触发停用。"
)


def _breaker_of(services: Mapping[str, Any]) -> Any:
    """取出熔断器。**取不到返回 None**（没装配降级链 / 测试替身）。"""
    llm = service_of(services, "llm")
    breaker = getattr(llm, "breaker", None)
    return breaker


def model_health(services: Mapping[str, Any], *, group_ref: str = "") -> dict[str, Any]:
    """组装「模型健康」区块。**永不抛异常** —— 它只是只读展示。"""
    body: dict[str, Any] = {
        "mode": "astrbot",
        "notice": NOTICE,
        "available": False,
        "enabled": False,
        "message": "",
        "threshold": 0,
        "cooldown_seconds": 0,
        "notify_interval_seconds": 0,
        "last_used": "",
        #: 实际降级次数（本进程）：配了 N 层保险到底有没有被用上，看它。
        "downgrades": 0,
        "stats": {},
        "models": [],
        "chain": {"group": [], "plugin_default": []},
        # 原因码 → 人话。前端**不硬编码**映射（否则日志/邮件/面板三处必然漂移）。
        "reason_labels": dict(REASON_LABELS),
    }

    runtime = services.get("relay")
    if runtime is not None and callable(getattr(runtime, "enabled", None)) and runtime.enabled():
        snapshot = getattr(runtime, "snapshot", None)
        routes = list(getattr(snapshot, "routes", ()) or ())
        body.update(
            {
                "mode": "relay",
                "available": True,
                "enabled": True,
                "message": (
                    "当前由低价中转站池接管模型审核。AstrBot 模型的熔断和降级链暂不参与调用；"
                    "请到「模型调用管理」查看线路状态、冷却与恢复。"
                ),
                "relay_summary": {
                    "routes": len(routes),
                    "enabled": sum(1 for route in routes if route.enabled),
                },
                "models": [],
            }
        )
        return body

    llm = service_of(services, "llm")
    if llm is None:
        body["message"] = "模型端口未装配（插件没启动完成）。"
        return body

    body["chain"] = _chains(services, group_ref)

    runtime = services.get("relay")
    if runtime is not None and callable(getattr(runtime, "enabled", None)) and runtime.enabled():
        return {
            "ok": False,
            "code": "not_supported",
            "detail": "当前由中转站模式接管，请到「模型调用管理」恢复对应线路。",
            "recovered": None,
        }
    breaker = _breaker_of(services)
    if breaker is None:
        # 老装配 / 单模型实现：如实说"没有降级链"，而不是假装健康。
        body["message"] = (
            "当前没有启用「模型自动降级」：判定只用配置里的那一个模型，"
            "它失败时这条消息按「未判定」处理（不处置、但会计数与告警）。"
        )
        return body

    body["available"] = True
    body["enabled"] = True
    try:
        body["threshold"] = int(breaker.threshold)
        body["cooldown_seconds"] = int(breaker.cooldown_seconds)
        body["stats"] = dict(breaker.stats())
        body["models"] = [dict(row) for row in breaker.snapshot()]
    except Exception as exc:  # pragma: no cover - 只读展示，绝不因它中断页面
        body["available"] = False
        body["message"] = f"读取模型状态失败：{type(exc).__name__}"
        return body

    # 通知间隔不进 breaker（它属于"发不发信"而不是"停不停用"），
    # 从端口上读 —— 没有就留 0，页面据 0 显示"不合并/未知"。
    body["notify_interval_seconds"] = int(
        getattr(llm, "notify_interval_seconds", 0) or 0
    )
    body["last_used"] = str(getattr(llm, "last_used", "") or "")
    body["downgrades"] = int(getattr(llm, "downgrades", 0) or 0)

    if not body["stats"].get("models"):
        body["message"] = (
            "还没有任何判定调用记录。本区块在第一条群消息送审之后才会有内容。"
        )
    return body


def _chains(services: Mapping[str, Any], group_ref: str) -> dict[str, list[str]]:
    """本次实际会用到的候选顺序：**该群配置的** + **插件级默认**。

    两个都给出，是为了回答"到底按哪个顺序走"：
    群级字段优先（与"每群一份配置"一致），没配才回落插件级。
    """
    group: list[str] = []
    target = str(group_ref or "").strip()
    policies = service_of(services, "group_policies")
    if target and policies is not None:
        getter = getattr(policies, "overrides", None)
        if callable(getter):
            try:
                raw = getter(target).get(keys.JUDGE_FALLBACK_PROVIDERS) or ()
                group = [str(item) for item in raw]
            except Exception:
                group = []

    plugin: list[str] = []
    settings = services.get("settings")
    if settings is not None:
        try:
            plugin = [
                str(item)
                for item in settings.get_lines(keys.JUDGE_FALLBACK_PROVIDERS, ())
            ]
        except Exception:
            plugin = []
    return {"group": group, "plugin_default": plugin}


def recover_models(services: Mapping[str, Any], provider_id: str = "") -> dict[str, Any]:
    """手动恢复：空 id = **全部恢复**。返回恢复的个数与最新状态。

    ### 为什么不做"二次确认"

    本项目对确认强度的判据是"**误操作的后果有多重**"：

    * 删库 / 全量清理 → 要确认词（不可恢复）；
    * 发消息 / 撤回 / 禁言 → 两步按钮（发出去了就收不回）；
    * **恢复一个本地计数器 → 不需要确认**：最坏的后果是"它下次失败时多试一次"，
      而且这也正是用户点它的目的。

    ⚠️ 过严的确认会训练人绕过它 —— 本项目在「数据清理」上刚踩过这个坑
    （清复读缓存也要输 DELETE，于是大家习惯性乱输）。
    """
    breaker = _breaker_of(services)
    if breaker is None:
        return {
            "ok": False,
            "code": "not_supported",
            "detail": "当前没有启用「模型自动降级」，没有需要恢复的模型。",
            "recovered": None,
        }
    key = str(provider_id or "").strip()
    try:
        count = int(breaker.recover(key))
    except Exception as exc:
        return {
            "ok": False,
            "code": "failed",
            "detail": f"恢复失败：{type(exc).__name__}",
            "recovered": None,
        }
    return {
        "ok": True,
        "code": "ok",
        "recovered": count,
        "provider_id": key,
        "detail": (
            f"已恢复 {count} 个模型的计数器。"
            if key
            else f"已恢复全部 {count} 个模型的计数器。"
        ),
        "models": model_health(services).get("models", []),
    }


__all__ = ["NOTICE", "model_health", "recover_models"]
