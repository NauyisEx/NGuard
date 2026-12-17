"""AstrBot 平台实例清单 —— **安全提取（绝不泄漏机密）**。

背景（用户的问题）
------------------
> 「AstrBot 本身可以创建多个 QQ 开放平台的机器人，那我们的插件怎么识别到底在
>   哪个机器人上生效呢？」

AstrBot 的 ``context.platform_manager.platform_insts`` 是一个 ``list[Platform]``：

* ``platform.meta()`` → ``PlatformMetadata``，含 ``.id``（**实例标识，就是事件里的
  ``platform_id``**）、``.name``（平台类型，如 ``qq_official``）、``.description``；
* ``platform.config`` → **原始配置字典**。

⚠️ ``platform.config`` 里**有 ``secret`` 之类的机密**。因此本模块只允许从中读
**appid 这一类公开标识**，其余键一律不碰、绝不下发。这里是"机器可检的边界" ——
面板带机密的那条测试就钉在它上面（``list_platform_instances`` 的输出里
不可能出现 secret / app_secret / token）。

设计边界
--------
* **只读**：不改任何配置。
* **不抛异常**：某个实例结构异常就跳过它并留痕，不让整份清单挂掉 —— 这照抄
  ``features.webui_settings.list_providers`` 的防御式写法。
"""

from __future__ import annotations

from typing import Any, Iterable

from core.log import get_logger

_log = get_logger()

#: 本插件支持的平台类型。与 ``features.platform_feature.SUPPORTED_PLATFORMS`` 同源口径。
DEFAULT_PLATFORM_TYPE = "qq_official"

#: **只允许**从 ``platform.config`` 里读这几个键（公开的应用标识）。
#: 任何"机密"（secret / app_secret / token / password…）都不在名单里 ——
#: 于是它们结构上不可能出现在响应里。
_SAFE_CONFIG_KEYS: tuple[str, ...] = ("appid", "app_id", "AppID", "AppId")

#: 描述 / 标注这类字符串的长度上限（防止异常实例把面板撑爆）。
_TEXT_MAX = 120


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()[:_TEXT_MAX]


def _meta_of(instance: Any) -> Any:
    """取 ``platform.meta()``；属性或方法两种形态都兼容，失败返回 ``None``。"""
    meta = getattr(instance, "meta", None)
    if callable(meta):
        try:
            return meta()
        except Exception as exc:
            _log.warning("[N-Guard] 读取平台实例元信息失败：%s", type(exc).__name__)
            return None
    return meta


def _instance_id(instance: Any, meta: Any) -> str:
    for source in (meta, instance):
        if source is None:
            continue
        value = getattr(source, "id", None)
        token = _text(value)
        if token:
            return token
    return ""


def _instance_type(instance: Any, meta: Any) -> str:
    for source in (meta, instance):
        if source is None:
            continue
        for name in ("name", "type"):
            token = _text(getattr(source, name, None))
            if token:
                return token
    return ""


def _safe_appid(instance: Any) -> str:
    """只从 ``platform.config`` 里读出公开的 appid，**绝不碰机密键**。"""
    cfg = getattr(instance, "config", None)
    if not isinstance(cfg, dict):
        return ""
    for key in _SAFE_CONFIG_KEYS:
        token = _text(cfg.get(key))
        if token:
            return token
    return ""


def _iter_instances(context: Any) -> Iterable[Any]:
    """从 context 里取出实例列表；取不到就返回空（不抛异常）。"""
    if context is None:
        return ()
    manager = getattr(context, "platform_manager", None)
    if manager is None:
        return ()
    insts = getattr(manager, "platform_insts", None)
    if insts is None:
        return ()
    try:
        return list(insts)
    except Exception as exc:
        _log.warning("[N-Guard] 列取平台实例失败：%s", type(exc).__name__)
        return ()


def list_platform_instances(
    context: Any, *, platform_type: str = DEFAULT_PLATFORM_TYPE
) -> list[dict[str, str]]:
    """列出匹配平台的实例，**只含可安全下发的字段**。

    每项形如 ``{"id": …, "type": …, "appid": …, "description": …}``。
    类型取不到时按"未知类型"处理：保守地**保留**（否则真实实例会因元信息缺失
    而从面板消失），但这不改变任何机密边界 —— 机密根本不在采集范围里。
    """
    out: list[dict[str, str]] = []
    for instance in _iter_instances(context):
        try:
            meta = _meta_of(instance)
            pid = _instance_id(instance, meta)
            if not pid:
                continue
            ptype = _instance_type(instance, meta)
            if platform_type and ptype and ptype != platform_type:
                continue
            out.append(
                {
                    "id": pid,
                    "type": ptype,
                    "appid": _safe_appid(instance),
                    "description": _text(getattr(meta, "description", None)) if meta else "",
                }
            )
        except Exception as exc:
            # 单个实例结构异常：跳过它并留痕，不让整份清单挂掉
            _log.warning("[N-Guard] 列取平台实例时跳过一项：%s", type(exc).__name__)
    return out


def label_of(instances: list[dict[str, str]], platform_id: str) -> str:
    """某实例的**人话标签**：优先备注 / 描述 → 实例 id → 「未知（历史记录）」。

    历史记录（``platform_id`` 为空）取不到任何实例，**如实**叫「未知（历史记录）」，
    绝不编一个看似合理的名字 —— 那是假信息。
    """
    token = str(platform_id or "").strip()
    if not token:
        return "未知（历史记录）"
    for item in instances:
        if str(item.get("id") or "") == token:
            return str(item.get("description") or "") or token
    # 实例当前不在线（已删除 / 未加载），但仍然是一个真实 id —— 用它本身当标签。
    return token


def single_instance_id(instances: list[dict[str, str]]) -> str:
    """当前**恰好只有一个**实例时返回它的 id，否则返回空串。

    供"只有一条实例才回填 / 自动启用"的迁移使用：多条时无法判断归属，
    **宁可留空也不猜**。
    """
    ids = [str(item.get("id") or "") for item in instances if str(item.get("id") or "")]
    return ids[0] if len(ids) == 1 else ""


__all__ = [
    "DEFAULT_PLATFORM_TYPE",
    "label_of",
    "list_platform_instances",
    "single_instance_id",
]
