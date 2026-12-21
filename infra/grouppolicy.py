"""群配置 —— 每个群一份自己的判定与处置姿态。

为什么值得单独做
----------------
不同群的诉求天然不同：技术群容忍度低、闲聊群容忍度高；有的群愿意授予
管理员权限自动处置，有的群只想收邮件。把"群"当作配置维度，是运营上最刚需的一层。

为什么它证明了"可扩展地基"
--------------------------
本模块**完全用公开扩展点实现**：一个 ``provide``（自带服务）、
一个 ``add_policy_layer``（注入策略层）、一个 ``add_dispatcher``（注入分发门）、
三条命令。``core/`` 与 ``main.py`` 的**装配逻辑**一行未改
（只往 ``ActionContext`` 与 ``EffectivePolicy`` 各加了一个字段）。
``tests/test_policy_layers.py`` 用一个同构的示范实现把这一点钉成了回归测试。

"每群一份配置"（2026-10-02 用户选定）
------------------------------------
**没有"全局策略 + 分群覆盖"两层。** 每个群一份独立配置：

* 群配置**管辖的字段**（见 :mod:`infra.groupfields`）只认群配置，
  全局页上的同名项不再参与；
* 其余是运行参数（插件总开关、SMTP 连接、限流、素材上限），继续继承全局
  —— SMTP 端口不可能每个群不一样；
* **没配过配置的群不审核**，由 ``ConfiguredGate`` 给出 ``group_not_configured`` 原因。

字段规格（白名单、校验、面板呈现元数据）在 :mod:`infra.groupfields`，
这里只负责"把字段套进策略"和"读写"。为保证调用方不用改，下面**再导出**了
``FIELD_SPECS`` / ``parse_field`` / ``describe_fields`` 等名字。
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any, Mapping

from core.log import get_logger
from core.policy import EffectivePolicy

from .grouppurge import purge_stale_fields
from .groupref import UNBOUND_REASON, binding_state
from .groupfields import (
    ALLOWED_FIELDS,
    FIELD_KINDS,
    FIELD_SPECS,
    PRIMARY_FIELDS,
    _GROUP_SCOPED,
    _encode,
    default_values,
    describe_fields,
    describe_for_panel,
    parse_field,
)

_log = get_logger()


# ---------------------------------------------------------------------------
# 策略层
# ---------------------------------------------------------------------------


def configured_baseline(
    global_policy: EffectivePolicy,
    template: Mapping[str, Any] | None = None,
) -> EffectivePolicy:
    """构造"已配置群"的基线策略。

    语义（用户 2026-10-02 明确选定）：**不要"全局策略 + 分群覆盖"两层**，
    每个群一份自己的配置。所以：

    * **群配置管辖的字段**（:data:`_GROUP_SCOPED`）→ 从 :class:`EffectivePolicy`
      的**默认值**出发，只认群配置里写了什么。全局页上那些字段不再参与；
    * **其余字段**（插件总开关、SMTP 连接参数、限流、素材大小上限、
      采集预算等**运行参数**）→ 继续继承全局 —— 它们本来就不可能按群配
      （SMTP 服务器是全局的，端口不可能每个群不一样）。

    这条边界是显式的、可测的：`_GROUP_SCOPED` 是唯一依据。

    ``template`` 是「新群默认模板」（见 :mod:`infra.grouptemplate`）：
    它是群级字段的**默认层**，只补上群配置**没写过**的字段。群写过的字段
    随后在 :meth:`GroupPolicyLayer.apply` 里覆盖上来，所以
    **已经单独设过某项的群不受模板影响；没单独设过的项跟随模板**。
    ``template`` 缺省/为空时行为与"没有模板"完全一致（回归保护）。
    """
    defaults = EffectivePolicy()
    if template:
        # 只认白名单字段；值已在 load/parse 阶段解析过（int / bool / 动作元组）。
        templ = {
            name: value
            for name, value in template.items()
            if name in FIELD_SPECS and value is not None
        }
        if templ:
            defaults = dataclasses.replace(defaults, **templ)
    carried = {
        f.name: getattr(global_policy, f.name)
        for f in dataclasses.fields(EffectivePolicy)
        if f.name not in _GROUP_SCOPED and f.name != "group_configured"
    }
    return dataclasses.replace(defaults, **carried)


class GroupPolicyLayer:
    """按"每群一份配置"解析策略。实现 :class:`core.policy.PolicyLayer`。

    **``apply`` 是同步的**（协议如此），因此这里读的是**内存快照**，
    不查库 —— 每条消息都查一次数据库是不可接受的。
    快照由 :class:`GroupPolicy` 在启动时加载、在每次写入后重载。
    """

    name = "group_policy"

    def __init__(
        self,
        snapshot: Mapping[str, Mapping[str, Any]] | None = None,
        template: Mapping[str, Any] | None = None,
    ) -> None:
        self._snapshot: Mapping[str, Mapping[str, Any]] = dict(snapshot or {})
        #: 新群默认模板（已解析值）—— 群级字段的**默认层**，由 GroupPolicy 推入。
        self._template: dict[str, Any] = dict(template or {})
        #: ★ v0.67.0：每群管理员名单（``group_ref → (成员标识, …)``）。
        #: 与 ``_snapshot`` 分开存：后者决定"这个群归不归我管"，前者只是权限名单。
        self._admins: dict[str, tuple[str, ...]] = {}

    def update(
        self,
        snapshot: Mapping[str, Mapping[str, Any]],
        template: Mapping[str, Any] | None = None,
    ) -> None:
        self._snapshot = dict(snapshot)
        # template=None 表示"只更新群快照、别动模板"（兼容既有单参调用）
        if template is not None:
            self._template = dict(template)

    def update_admins(self, admins: Mapping[str, Any] | None) -> None:
        """替换"每群管理员"快照。

        ⚠️ 传 ``None`` 表示"这次没读到" ⇒ **保持原样**（见 ``list_all_group_admins``
        的约定：一次读失败不该让所有管理员当场失效）。
        """
        if admins is None:
            return
        cleaned: dict[str, tuple[str, ...]] = {}
        for group_ref, refs in (admins or {}).items():
            key = str(group_ref or "").strip()
            if not key:
                continue
            values = tuple(
                str(r).strip() for r in (refs or ()) if str(r or "").strip()
            )
            if values:
                cleaned[key] = values
        self._admins = cleaned

    @property
    def admins(self) -> Mapping[str, tuple[str, ...]]:
        return dict(self._admins)

    def set_template(self, template: Mapping[str, Any] | None) -> None:
        """**热更新**默认模板 —— 保存模板后立刻生效，不需要重启。"""
        self._template = dict(template or {})

    @property
    def template(self) -> Mapping[str, Any]:
        return dict(self._template)

    @property
    def groups(self) -> tuple[str, ...]:
        return tuple(self._snapshot)

    def is_configured(self, group_ref: str) -> bool:
        return str(group_ref or "") in self._snapshot

    def apply(
        self, policy: EffectivePolicy, envelope: Any, settings: Any
    ) -> EffectivePolicy:
        group_ref = str(getattr(envelope, "group_ref", "") or "")
        configured = self._snapshot.get(group_ref)
        #: ★ v0.67.0：本群管理员名单。**两条分支都要带上** ——
        #: 未配置的群虽然不审消息，但**命令仍然可用**（分发门有命令兜底），
        #: 那里面同样要判"这个人是不是本群管理员"。
        base = configured_baseline(policy, self._template)
        admins = tuple(self._admins.get(group_ref, ()))
        if admins:
            base = dataclasses.replace(base, admin_refs=admins)

        if not configured:
            # **未配置的群不审核**（每群一份配置的直接推论）。
            #
            # ⚠️ 2026-10-03 修正：策略仍按「新群默认模板」算。
            # 以前这里沿用全局 policy，于是模板里的判定模型 / 提示词在"未配置的群"
            # 上完全取不到 —— 用户删光所有群、只留一份默认模板时，测试面板会说
            # "没有可用的判定模型"，而模型明明配在模板里。
            # group_configured=False 照给，所以线上**依旧不审核**这些群。
            return dataclasses.replace(
                base, group_configured=False, review_enabled=False
            )

        changes = {
            key: value
            for key, value in configured.items()
            if key in FIELD_SPECS and value is not None
        }
        try:
            resolved = dataclasses.replace(base, **changes)
        except Exception as exc:
            # 配置应用失败不能导致免审 —— 退回基线（该群仍按默认策略受审）
            _log.warning("[N-Guard] 应用群配置失败（已退回基线）：%s", type(exc).__name__)
            resolved = base

        # 按消息判断，无需定时任务，也不把暂停状态写回手动开关。
        if (resolved.review_enabled and resolved.review_schedule_enabled
                and not _daily_review_window_active(
                    resolved.review_schedule_start, resolved.review_schedule_end
                )):
            return dataclasses.replace(
                resolved, review_enabled=False, review_schedule_active=False
            )
        return resolved


def _daily_review_window_active(start: str, end: str, current: str = "") -> bool:
    """判断当前服务器本地时间是否位于每日时段内，起点包含、终点不含。"""
    clock = str(current or datetime.now().strftime("%H:%M"))
    if start == end:
        return True
    if start < end:
        return start <= clock < end
    return clock >= start or clock < end



# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class GroupPolicy:
    """分群策略的读写与快照管理。

    * ``reload()``：从存储读全量覆盖，重建快照并推给策略层；
    * ``set/unset``：写库成功后**立即重载**，保证命令生效无需重启。

    刻意不做"懒加载 + 版本轮询"：覆盖表很小（几个群 × 几个字段），
    全量重载比轮询简单且没有延迟窗口。
    """

    def __init__(self, store: Any = None, layer: GroupPolicyLayer | None = None) -> None:
        self._store = store
        self._layer = layer or GroupPolicyLayer()
        self._snapshot: dict[str, dict[str, Any]] = {}
        self._template: dict[str, Any] = {}
        self._load_failures = 0

    @property
    def layer(self) -> GroupPolicyLayer:
        return self._layer

    @property
    def template(self) -> Mapping[str, Any]:
        """当前生效的新群默认模板（已解析值）。面板与策略层都从这里取。"""
        return dict(self._template)

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    async def reload(self) -> int:
        """全量重载快照。返回覆盖条目数。**永不抛异常。**"""
        snapshot: dict[str, dict[str, Any]] = {}
        #: 库里已经不存在于 FIELD_SPECS 的覆盖字段 —— 读完统一清理。
        stale: list[tuple[str, str]] = []
        if self.ready:
            try:
                rows = await self._store.list_group_policies()
            except Exception as exc:
                self._load_failures += 1
                _log.warning("[N-Guard] 加载分群策略失败：%s", type(exc).__name__)
                rows = []
            for row in rows:
                group = str(row.get("group_ref", ""))
                field = str(row.get("field", ""))
                if not group or field not in FIELD_SPECS:
                    # 不在 FIELD_SPECS 里的字段**永远不可能生效**（运行时只认这份名单）。
                    # 攒起来，读完统一清掉 —— 理由见下面 `if stale:` 那段。
                    if group and field:
                        stale.append((group, field))
                    continue
                try:
                    snapshot.setdefault(group, {})[field] = parse_field(
                        field, str(row.get("value", ""))
                    )
                except ValueError:
                    _log.warning(
                        "[N-Guard] 分群覆盖值非法，已忽略：%s=%s（群 %s）",
                        field,
                        row.get("value"),
                        group[:12],
                    )
        if stale:
            # 已废弃的字段**永远不可能生效**（运行时只认 FIELD_SPECS）。
            # 清掉比每次启动刷 warning 好 —— 一直刷同样的告警会训练人忽略告警。
            # 实现见 infra/grouppurge.py（本文件贴着 400 行预算，按规矩拆出去）。
            await purge_stale_fields(self._store, stale)

        self._snapshot = snapshot
        await self._load_template()
        #: ★ v0.67.0：每群管理员名单。**读失败传 None** ⇒ 层保留上一份，
        #: 不能让一次数据库抖动把所有人的管理员身份抹掉。
        admins: dict[str, list[str]] | None = {}
        if self.ready:
            try:
                admins = await self._store.list_all_group_admins()
            except Exception as exc:  # noqa: BLE001
                self._load_failures += 1
                _log.warning("[N-Guard] 加载群管理员失败：%s", type(exc).__name__)
                admins = None
        self._layer.update_admins(admins)
        self._layer.update(snapshot)
        # 模板与群快照一起推给策略层 —— 保存后立即生效，无需重启。
        self._layer.set_template(self._template)
        return sum(len(v) for v in snapshot.values())

    async def _load_template(self) -> None:
        """读取「新群默认模板」（**永不抛异常**，失败按"无模板"处理并留痕）。"""
        from .grouptemplate import load_template_safe

        self._template = dict(await load_template_safe(self._store))

    async def save_template(
        self, fields: Mapping[str, Any]
    ) -> tuple[int, dict[str, str]]:
        """保存模板并**立即热更新**。返回 ``(成功条数, {字段: 失败原因})``。

        与 :meth:`set_many` 一样：写成功后立刻重载，保证"保存即生效"。
        逐项回报失败原因，面板才能指出是哪一项填错了（禁止假成功）。
        """
        if not self.ready:
            return 0, {str(name): "存储未就绪" for name in (fields or {})}
        from .grouptemplate import save_template as _save

        saved, errors = await _save(self._store, fields)
        if saved:
            await self.reload()
        return saved, errors

    async def set(self, group_ref: str, field: str, value: str) -> bool:
        """写入一条覆盖。**返回是否真的写进去了**（禁止假成功）。"""
        if not self.ready:
            return False
        try:
            parsed = parse_field(field, value)
        except ValueError as exc:
            _log.info("[N-Guard] 拒绝非法的分群覆盖：%s", exc)
            return False
        changed = await self._store.set_group_policy(
            group_ref, str(field).strip(), _encode(parsed)
        )
        if changed:
            await self.reload()
        return changed

    async def unset(self, group_ref: str, field: str = "") -> int:
        if not self.ready:
            return 0
        removed = await self._store.unset_group_policy(group_ref, field)
        if removed:
            await self.reload()
        return removed

    async def set_many(
        self, group_ref: str, fields: Mapping[str, Any]
    ) -> tuple[int, dict[str, str]]:
        """批量写入群配置。返回 ``(成功条数, {字段: 失败原因})``。

        与逐条 :meth:`set` 的区别：**逐条给出失败原因**，而且只在最后重载一次快照。

        为什么要给原因：面板上"保存"若只回一句"失败"，填的人根本不知道
        是字段名写错了还是取值范围不对 —— 那和静默失效差不多。
        """
        if not self.ready:
            return 0, {str(name): "存储未就绪" for name in fields}
        group = str(group_ref or "").strip()
        if not group:
            return 0, {"*": "群标识为空"}

        errors: dict[str, str] = {}
        parsed: dict[str, Any] = {}
        for name, value in (fields or {}).items():
            key = str(name)
            try:
                parsed[key] = parse_field(key, value if isinstance(value, str) else _encode(value))
            except ValueError as exc:
                errors[key] = str(exc)

        if not parsed or any(key.startswith("review_schedule_") or key == "actions" for key in errors):
            return 0, errors
        saved = 0
        # 身份先于写入：没有绑定记录的群标识一律拒收（见 infra/groupref.py）。
        # 在这里判一次、给出**可读原因**，比让每个字段各自报"写入未生效"有用得多。
        if await binding_state(self._store, group) is False:
            return 0, {str(name): UNBOUND_REASON for name in parsed}
        batch = getattr(self._store, "set_group_policies", None)
        if callable(batch):
            values = {name: _encode(value) for name, value in parsed.items()}
            try:
                if not await batch(group, values):
                    return 0, {**errors, "*": "写入失败，本次配置未生效"}
                saved = len(values)
            except Exception as exc:
                return 0, {**errors, "*": f"写入失败（{type(exc).__name__}）"}
        else:
            # 保留对只提供逐项写入接口的存储适配器的支持。
            for name, value in parsed.items():
                try:
                    if await self._store.set_group_policy(group, name, _encode(value)):
                        saved += 1
                    else:
                        errors[name] = "写入未生效"
                except Exception as exc:
                    errors[name] = f"写入失败（{type(exc).__name__}）"

        if saved:
            # 写成功后**立即重载** —— 和命令路径一样，不需要重启
            await self.reload()
        return saved, errors

    def overrides(self, group_ref: str) -> Mapping[str, Any]:
        return dict(self._snapshot.get(str(group_ref), {}))

    def is_configured(self, group_ref: str) -> bool:
        """该群是否已经建过配置（哪怕只设了一个字段）。"""
        return str(group_ref or "") in self._snapshot

    def stats(self) -> Mapping[str, Any]:
        return {
            "ready": self.ready,
            "groups": len(self._snapshot),
            "entries": sum(len(v) for v in self._snapshot.values()),
            # 模板项数：让"默认模板配了几项"在总览里可见
            "template_fields": len(self._template),
            "load_failures": self._load_failures,
        }


#: 注：``_encode``（"解析后的值 → 存储字符串"）**只有一份实现**，在
#: :mod:`infra.groupfields`，由本文件顶部 import 进来。
#: 原先本文件末尾又定义了一遍同名函数，把 import 的那份遮住了 —— 同一件事
#: 两份实现，改一处另一处不动也不会有人发现（当时内容相同才没出事，
#: 但它随时会变成"假绿"）。已删除，只留 import。


__all__ = [
    "ALLOWED_FIELDS",
    "FIELD_KINDS",
    "FIELD_SPECS",
    "PRIMARY_FIELDS",
    "GroupPolicy",
    "GroupPolicyLayer",
    "configured_baseline",
    "default_values",
    "describe_fields",
    "describe_for_panel",
    "parse_field",
]
