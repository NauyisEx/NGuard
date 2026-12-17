"""设置页的**面板侧**支持 —— 可用模型清单（给"下拉选已有模型"用）。

字段清单 / 主题分组 / 校验都在 :mod:`features.settings_schema` 与
:mod:`features.settings_validate`，本模块只留"要问框架才能拿到的东西"。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()


def _text(value: Any) -> str:
    """把任意值转成去空白字符串；``None`` 与空串都返回 ``""``。"""
    if value is None:
        return ""
    return str(value).strip()


def _config_of(item: Any) -> Mapping[str, Any]:
    """取 ``provider_config`` 字典；不是 Mapping 时返回空字典（不抛异常）。"""
    cfg = getattr(item, "provider_config", None)
    return cfg if isinstance(cfg, Mapping) else {}


def _attr_of(item: Any, names: tuple[str, ...]) -> str:
    """按候选属性名逐级取值，返回第一个非空的字符串。

    真实 AstrBot 的 ``Provider`` **没有** ``provider_id`` 也没有 ``id`` ——
    id 在 ``provider_config["id"]``、模型名在 ``provider_config["model"]``
    （见 ``astrbot/core/provider/provider.py`` 的 ``AbstractProvider``）。
    这里保留对旧结构 / 其它实现（只暴露 ``provider_id`` / ``id`` / ``name``）的兜底，
    任何一步失败都不能抛异常 —— 取不到就跳过这一项。
    """
    for name in names:
        try:
            value = getattr(item, name, None)
        except Exception:
            value = None
        text = _text(value)
        if text:
            return text
    return ""


def _provider_id(item: Any, cfg: Mapping[str, Any]) -> str:
    """provider id 的取值链：``provider_config["id"]`` → 旧属性 → 最后才用 model 兜底。"""
    return (
        _text(cfg.get("id"))
        or _attr_of(item, ("provider_id", "id", "name"))
        or _text(cfg.get("model"))
    )


def _provider_label(item: Any, cfg: Mapping[str, Any], pid: str) -> str:
    """显示名：优先真实结构里的 ``provider_config["model"]``，再退到运行期模型名。"""
    model = _text(cfg.get("model")) or _attr_of(item, ("model_name", "model", "name"))
    if not model:
        getter = getattr(item, "get_model", None)
        if callable(getter):
            try:
                model = _text(getter())
            except Exception:
                model = ""
    return f"{model}（{pid}）" if model and model != pid else pid


def list_providers(context: Any) -> list[dict[str, str]]:
    """列出 AstrBot 里**已配置的模型**，供面板做下拉。

    为什么需要它：让用户手填 ``provider id`` 是不现实的 ——
    他记不住 id，也不知道自己配过哪些。旧做法（手填）的结果就是
    "判定模型一直是空的"，语义判定压根不跑。
    """
    out: list[dict[str, str]] = []
    if context is None:
        return out
    getter = getattr(context, "get_all_providers", None)
    if not callable(getter):
        return out
    try:
        items = getter() or ()
    except Exception as exc:
        # 取清单这一步失败只记一条诊断，不抛 —— 面板少个下拉 ≠ 插件坏了
        _log.warning("[N-Guard] 列取模型清单失败：%s", type(exc).__name__)
        return out

    for item in items:
        try:
            cfg = _config_of(item)
            pid = _provider_id(item, cfg)
            if not pid:
                continue
            out.append({"id": pid, "label": _provider_label(item, cfg, pid)})
        except Exception as exc:
            # 单个 Provider 结构异常，跳过它并留痕，不让整张清单挂掉
            _log.warning("[N-Guard] 列取模型时跳过一项：%s", type(exc).__name__)
    return out


def known_provider_ids(context: Any) -> set[str] | None:
    """AstrBot 里**已配置的模型 id 集合**。**拿不到返回 ``None``**。

    为什么用 ``None`` 而不是空集合表示"拿不到"：并发额度里"声明了却没匹配到任何模型"
    是**要报警**的状态（用户写 ``Cheap/Key1=1``，真实 id 却是 ``cheap/key1`` ⇒ 该项
    静默变成不限流 ⇒ 1302 照旧复发）。若取不到清单却回一个空集合，就会把**每一项**
    都误报成"没匹配上" —— 那是一种新的、更吵的假警报，会让人从此不再看这个提示。
    所以调用方必须能区分"检查过、没对上的有 N 个"与"这次压根没检查"。
    """
    if context is None:
        return None
    getter = getattr(context, "get_all_providers", None)
    if not callable(getter):
        return None
    try:
        items = getter() or ()
    except Exception as exc:
        _log.warning("[N-Guard] 取模型清单失败（本次不做并发额度匹配检查）：%s",
                     type(exc).__name__)
        return None
    ids: set[str] = set()
    for item in items:
        try:
            pid = _provider_id(item, _config_of(item))
        except Exception:                     # 单个 Provider 结构异常不该毁掉整次检查
            continue
        if pid:
            ids.add(pid)
    return ids


__all__ = ["known_provider_ids", "list_providers"]
