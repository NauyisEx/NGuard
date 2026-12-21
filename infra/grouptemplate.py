"""新群默认模板 —— 群级字段的「默认层」。

为什么需要它
------------
用户 2026-10-02 选定「每群一份配置」：每个群一份独立配置，没配置的群不审核。
直接推论就是：**每新建一个群，都要把提示词 / 模型 / 处置 / 收件人重配一遍**。
用户的原话只有一句：「加一个新群默认模板」。

为什么模板是「默认层」而不是「复制一份」
--------------------------------------
模板只提供**没被单独设置过**的字段的默认值；某个群一旦显式设过某项，就以群值为准。
如果实现成「建群时把模板复制成一份群配置」，会有两个后果：
① 之后改模板对已经建好的群**完全不生效**（模板沦为一次性脚手架）；
② 每个群都存一份完整副本，改一处要改 N 处 —— 正是旧项目「改 A 坏 B」的来源。
所以模板是**解析期叠加的默认层**（见 :func:`infra.grouppolicy.configured_baseline`），
不是写库时的复制。

为什么不用 ``group_policies`` 表存模板
--------------------------------------
``group_policies`` 的每一行都按 ``group_ref`` 归属某个**真实群**。把模板塞成一个
特殊的 ``group_ref``，``GroupPolicyLayer.groups`` 与未配置门 ``ConfiguredGate``
就会把它当成一个真群：面板的群列表、统计、"哪些群已配置"全都被污染，
而且**任何一处忘记过滤都会静默失效**。模板根本不是群，放 ``plugin_settings``
表的**单个键** ``group_template`` 最干净：天然只有一个、天然不属于任何群，
也就不需要任何过滤。存储里放的是**编码后的字符串**（JSON 友好），
读回时用 :func:`infra.groupfields.parse_field` 还原成策略字段能接受的值。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger

from .groupfields import FIELD_SPECS, _encode, parse_field

_log = get_logger()

#: 模板在 ``plugin_settings`` 表里的键（单键，不新增表）。
TEMPLATE_KEY = "group_template"

#: 模板字段数上限。合法字段本就只有 ``len(FIELD_SPECS)`` 个，
#: 这里再显式挡一次：防止有人往这个库键里塞几千个无关键把存储撑大。
TEMPLATE_MAX_FIELDS = len(FIELD_SPECS)


def parse_template(fields: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """校验并编码模板字段。返回 ``(编码后的模板, {字段: 失败原因})``。

    零信任的三条：

    * 字段名不在 :data:`FIELD_SPECS` → 该项进 ``failed``（**绝不静默忽略**）；
    * 值过不了 :func:`parse_field` → 该项进 ``failed``；
    * 其余合法项照常编码 —— 部分失败不影响其余项落库。
    """
    encoded: dict[str, str] = {}
    errors: dict[str, str] = {}
    for name, value in (fields or {}).items():
        key = str(name)
        try:
            parsed = parse_field(
                key, value if isinstance(value, str) else _encode(value)
            )
        except ValueError as exc:
            errors[key] = str(exc)
            continue
        encoded[key] = _encode(parsed)
    return encoded, errors


async def load_template(store: Any) -> dict[str, Any]:
    """从 ``plugin_settings`` 读模板，解析成 ``{字段: 已解析值}``。

    非法项（手改库 / 降级残留）**忽略并留痕**，不让一条坏数据把整个模板带崩。
    策略层是同步接口，所以调用方（``GroupPolicy.reload``）会把结果缓存进内存。
    """
    if store is None:
        return {}
    raw = await store.load_settings()
    stored = raw.get(TEMPLATE_KEY)
    if not isinstance(stored, Mapping):
        return {}
    out: dict[str, Any] = {}
    for name, value in stored.items():
        key = str(name)
        try:
            out[key] = parse_field(key, value if isinstance(value, str) else _encode(value))
        except ValueError:
            _log.warning("[N-Guard] 忽略非法的默认模板项：%s=%s", key, value)
    return out


async def save_template(
    store: Any, fields: Mapping[str, Any]
) -> tuple[int, dict[str, str]]:
    """校验 → 写入 ``plugin_settings`` 的单个键。返回 ``(成功条数, {字段: 失败原因})``。

    时段或执行动作非法时拒绝整份模板，避免覆盖已有保护。其他非法字段逐项报错。
    """
    values = dict(fields or {})
    # 体积上限：先于任何解析，避免有人用超大对象耗尽内存与存储。
    if len(values) > TEMPLATE_MAX_FIELDS:
        return 0, {"*": f"字段太多（{len(values)} 项，最多 {TEMPLATE_MAX_FIELDS} 项）"}
    if store is None or not getattr(store, "ready", False):
        return 0, {str(name): "存储未就绪" for name in values}

    encoded, errors = parse_template(values)
    if not encoded or any(key.startswith("review_schedule_") or key == "actions" for key in errors):
        return 0, errors
    try:
        written = int(await store.save_settings({TEMPLATE_KEY: encoded}))
    except Exception as exc:
        return 0, {**errors, "*": f"写入失败（{type(exc).__name__}）"}
    if not written:
        return 0, {**errors, "*": "写入未生效"}
    return len(encoded), errors


def template_values(policies: Any) -> dict[str, Any]:
    """取服务当前的模板值（已解析）。服务不存在 / 未提供模板时返回空。"""
    getter = getattr(policies, "template", None)
    if getter is None:
        return {}
    value = getter() if callable(getter) else getter
    return dict(value) if isinstance(value, Mapping) else {}


def panel_fields(policies: Any) -> list[dict[str, Any]]:
    """把模板当成某群的"当前值"，交给面板渲染。

    复用 :func:`infra.groupfields.describe_for_panel` ——
    面板因此**不硬编码任何字段名**，加一个可配项前端自动多出对应控件。
    """
    from .groupfields import describe_for_panel

    return describe_for_panel(template_values(policies))


async def load_template_safe(store: Any) -> dict[str, Any]:
    """读模板，**永不抛异常**；失败按"无模板"处理并留痕。

    为什么单独一个包装：读不出来时用户会看到"默认值全没了"，
    必须能在日志里查到原因；同时它不能把 `GroupPolicy.reload()` 带崩。
    """
    try:
        return dict(await load_template(store))
    except Exception as exc:
        _log.warning(
            "[N-Guard] 读取新群默认模板失败（本次按无模板处理）：%s",
            type(exc).__name__,
        )
        return {}


__all__ = [
    "TEMPLATE_KEY",
    "TEMPLATE_MAX_FIELDS",
    "load_template",
    "panel_fields",
    "parse_template",
    "save_template",
    "template_values",
]


async def apply_template_to_group(store: Any, group_ref: str) -> int:
    """把默认模板**复制一份**给某个群（绑定成功时调用）。返回写入条数。

    用户 2026-10-03 的模型（原话，这段语义是他定的）：

        「新建群，然后把你默认配置复制一遍到这个新建群不就好了？
          用户再改这个新建群的具体配置。」
        「用户不改的话，因为这个复制本来就是从新建群默认模板来的，
          那不就相当于不配置的时候跟随默认设置吗？」

    **说得对**：复制一次在效果上就等于"跟随默认"，根本不需要"跟随 / 覆盖"
    那套机制 —— 那是上一版绕的弯（他一句「有那么复杂吗」点明了）。
    以后他改哪项，就改这个群自己那份。

    独立成函数的理由：``infra/pairing.py`` 贴着 400 行预算，而"把模板应用到某群"
    本来就是模板模块的职责，不是绑定模块的。
    """
    group = str(group_ref or "").strip()
    if store is None or not group:
        return 0
    template = await load_template(store)
    batch = getattr(store, "set_group_policies", None)
    if callable(batch):
        values = {str(name): _encode(value) for name, value in template.items()
                  if name and value is not None}
        try:
            if await batch(group, values or {"review_enabled": "1"}):
                return len(values)
        except Exception as exc:
            _log.warning("[N-Guard] 写入群 %s… 的模板失败：%s", group[:12], type(exc).__name__)
        return 0

    written = 0
    for name, value in (template or {}).items():
        key = str(name or "")
        if not key or value is None:
            continue
        try:
            encoded = _encode(value)
            if await store.set_group_policy(group, key, encoded):
                written += 1
        except Exception as exc:
            _log.warning("[N-Guard] 复制模板项 %s 到 %s… 失败：%s", key, group[:12], type(exc).__name__)
    if not written:
        # 模板为空（还没配过模板）时至少打开审核开关 ——
        # 否则"绑定成功却完全不审核"看起来就像插件坏了。
        try:
            await store.set_group_policy(group, "review_enabled", "1")
        except Exception as exc:
            _log.warning("[N-Guard] 新群启用审核失败（%s）：%s", group[:12], type(exc).__name__)
    return written
