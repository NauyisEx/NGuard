"""「群与绑定」视图的数据构造（从 ``features/webui_views.py`` 拆出）。

为什么单独一支
--------------
``webui_views.py`` 已**正好 400 行**（兜底上限），而本视图需要新增
「同一个群有多条绑定记录」的提示 —— 按项目纪律「逻辑膨胀要拆文件，不抬预算」，
只能把 ``build_groups`` 整体搬出来。搬出后 ``webui_views`` 再导出同名函数，
调用方（路由装配与既有测试）一行都不用改。

本模块同时回答用户问过的两个问题
--------------------------------
> 「我把同一个群绑定了两遍……那配置哪一套生效呢？」
> 「我撤销了，怎么还在审？」

因此每行都带 **``config_note``**（配置按群保存的归属说明），
存在多条生效绑定时再额外带 **``duplicate_hint``**。

⚠️ ``duplicate_hint`` **只描述现状，不掩盖**：撤销一条不会解除绑定、
也不会清掉群配置，所以那个群会继续审核。这是事实，界面要如实说出，
而不是假装"撤销即解绑"。真正的去重约束在存储层
（见 :mod:`infra.storage_pairings`）—— **不自动删用户的重复记录**，
由用户逐条撤销清理。
"""

from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

from core import keys
from core.log import get_logger
from features.capability_notes import message_capabilities, unavailable_capabilities
from features.groupmeta_feature import member_role_label
from features.platform_instances import label_of, list_platform_instances
from features.groupmeta_view import describe_meta
from features.webui_view_common import (
    STATUS_LABELS,
    render_value,
    service_of,
)
from infra.grouptemplate import panel_fields, template_values
from infra.storage_pairings import STATUS_BOUND, STATUS_PENDING

_log = get_logger()

#: 本群管理员名单上限的**默认值 / 硬顶**。
#: 为什么给两个数：面板上的上限必须**可调**（项目纪律：新增任何上限都要给旋钮），
#: 但也不许无上限地存 —— 一次粘贴几千个标识多半是误操作。
#: ⇒ 真实取值走 `advanced.group_admin_max`（默认 ``MAX_GROUP_ADMINS``，
#: schema 的 ``maximum`` 是 ``GROUP_ADMIN_MAX_HARD``）。**超了拒绝保存，
#: 绝不静默截断**（截断等于悄悄丢人）。
MAX_GROUP_ADMINS = 200
GROUP_ADMIN_MAX_HARD = 512


def group_admin_max_of(services: Mapping[str, Any]) -> int:
    """本群管理员名单上限（读配置；缺失/异常按默认值 —— 与别的 ``*_of`` 同口径）。"""
    settings = service_of(services, "settings")
    if settings is None:
        return MAX_GROUP_ADMINS
    try:
        return int(
            settings.get_float(
                keys.ADV_GROUP_ADMIN_MAX, float(MAX_GROUP_ADMINS),
                minimum=1,
            )
        )
    except Exception:
        return MAX_GROUP_ADMINS


def _enabled_platform_ids(settings: Any) -> list[str]:
    """读生效实例白名单（``keys.ENABLED_PLATFORM_IDS``）。

    配置缺失 / 读取异常一律回退空列表 —— 面板据此显示"一个都没启用"的红色警告，
    与运行期的行为一致（空 = 一个都不管）。
    """
    if settings is None:
        return []
    try:
        return [str(item) for item in settings.get_items(keys.ENABLED_PLATFORM_IDS, ()) if item]
    except Exception:
        return []


def _is_configured(policies: Any, group_ref: str) -> bool:
    if policies is None or not group_ref:
        return False
    checker = getattr(policies, "is_configured", None)
    if not callable(checker):
        return False
    try:
        return bool(checker(group_ref))
    except Exception:
        return False


def _config_fields(policies: Any, group_ref: str) -> list[dict[str, Any]]:
    """该群当前配置的字段清单（含默认值），供面板渲染表单。"""
    if policies is None or not group_ref:
        return []
    getter = getattr(policies, "overrides", None)
    current: dict[str, Any] = {}
    if callable(getter):
        try:
            current = dict(getter(group_ref))
        except Exception:
            current = {}
    try:
        from infra.grouppolicy import describe_for_panel

        # 模板是"默认层"：未单独设置过的字段回显模板值，于是打开一个群
        # 看到的就是模板值、点保存即落地；已单独设过的项仍以群值为准。
        current = {**template_values(policies), **current}
        return describe_for_panel(current)
    except Exception:
        return []


def _config_note(group_ref: str, binding_count: int) -> str:
    """配置归属说明 —— 直接回答"改哪一条才算数"。"""
    if not group_ref:
        return "这条还没绑定到具体群，暂不能配置。"
    if binding_count > 1:
        return (
            f"配置按群保存：这个群有 {binding_count} 条绑定记录，"
            "改哪一条都是改同一份配置。"
        )
    return "配置按群保存：这个群只有 1 条绑定记录，改它即可。"


def _duplicate_hint(binding_count: int) -> str:
    """同一个群有多条生效绑定时给出的**如实提示**（正常群返回空串）。"""
    if binding_count <= 1:
        return ""
    return (
        f"这个群有 {binding_count} 条绑定记录（同一个群只该有一条生效绑定）。"
        "撤销其中任意一条不会解除绑定，该群仍会继续审核；"
        "要彻底解绑需逐条撤销，再清空该群配置。"
    )


# 本群管理员名单（v0.67.0）—— 只在本群生效；全局名单所有群都认


def global_admins(services: Mapping[str, Any]) -> list[str]:
    """全局管理员名单（``admin_ids``）—— **所有群都认**。"""
    settings = services.get("settings")
    if settings is None:
        return []
    try:
        return [str(x).strip() for x in settings.get_items(keys.ADMIN_IDS, ()) if str(x).strip()]
    except Exception:
        return []


async def build_group_admins(
    services: Mapping[str, Any], *, group_ref: str
) -> dict[str, Any]:
    """只读：本群名单 + 全局名单。"""
    store = services.get("store")
    ready = bool(getattr(store, "ready", False))
    rows = await store.list_group_admins(group_ref) if ready else []
    globals_ = global_admins(services)
    return {
        "ready": ready,
        "group_ref": group_ref,
        "rows": [dict(row) for row in rows],
        "global": globals_,
        "global_count": len(globals_),
        "max": group_admin_max_of(services),
        "notice": "" if ready else "存储未就绪，读不到本群管理员名单。",
    }


async def _reload_policies(services: Mapping[str, Any]) -> tuple[bool, str]:
    """热更新策略快照。**失败只如实回报**，不让"已保存"跟着一起失败。"""
    policies = services.get("group_policies")
    reloader = getattr(policies, "reload", None)
    if not callable(reloader):
        return False, "分群策略服务未装配或不支持热更新"
    try:
        await reloader()
        return True, ""
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 群管理员名单热更新失败：%s", type(exc).__name__)
        return False, type(exc).__name__


async def _clear_global_admins(services: Mapping[str, Any]) -> tuple[bool, str]:
    """清空全局管理员：**库与实例都改**（只改一边 = 面板显示旧值）。"""
    store, settings = services.get("store"), services.get("settings")
    written = 0
    try:
        if store is not None:
            written = int(await store.save_settings({keys.ADMIN_IDS: ""}) or 0)
        if settings is not None:
            settings.replace_values({**dict(settings.as_dict() or {}), keys.ADMIN_IDS: ""})
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 清空全局管理员失败：%s", type(exc).__name__)
    return (True, "") if written else (False, "写库未生效（重启后可能回旧值）")


async def save_group_admins(
    services: Mapping[str, Any], *, group_ref: str, senders: Sequence[str],
    clear_global: bool = False,
) -> dict[str, Any]:
    """**整份替换**本群名单；可选清空全局名单。返回体**如实**说明发生了什么。"""
    store = services.get("store")
    empty: dict[str, Any] = {"group_ref": group_ref, "count": 0, "rows": [], "notice": ""}
    if store is None or not getattr(store, "ready", False):
        return {"ok": False, "code": "not_ready", "detail": "存储未就绪，名单没有保存。", **empty}
    final = [str(x).strip() for x in senders if str(x).strip()]
    count = int(await store.replace_group_admins(group_ref, final, added_by="panel") or 0)
    if final and not count:
        return {
            "ok": False, "code": "write_failed",
            "detail": "写入名单失败（存储层没有报错细节）。", **empty,
        }
    notice = ""
    if clear_global:
        cleared, why = await _clear_global_admins(services)
        notice = ("已清空全局管理员，其他群不再认他们。" if cleared
                  else f"全局管理员没有清干净：{why}")
    reloaded, reload_error = await _reload_policies(services)
    detail = f"已保存本群 {count} 名管理员。"
    if not reloaded:
        detail = (f"已保存本群 {count} 名管理员，但热更新失败（{reload_error}）—— "
                  "新名单要重启 AstrBot 后才会生效。")
    globals_ = global_admins(services)
    return {
        "ok": True, "code": "" if reloaded else "reload_failed", "detail": detail,
        "group_ref": group_ref, "count": count,
        "rows": [dict(row) for row in (await store.list_group_admins(group_ref) if count else [])],
        "global": globals_, "global_count": len(globals_),
        "reloaded": reloaded, "notice": notice,
    }



async def build_groups(services: Mapping[str, Any]) -> dict[str, Any]:
    """群列表：绑定信息（备注/自填群号）+ 分群策略覆盖。

    ⚠️ 必须输出 ``record_id``
    ------------------------
    面板上的「撤销」按钮需要**一条记录的稳定标识**才能撤销它。
    一开始这里只给了 ``label``，于是撤销只能按备注找 —— 对
    **待绑定（pending）** 的记录**永远失败**：那种记录的 ``group_ref``
    是空串，而按群撤销要求 ``group_ref`` 非空。结果是"点了没反应，
    也不报错"。``record_id`` 就是库里的主键（码的哈希），
    **对 pending 与 bound 都成立**。
    """
    bindings = service_of(services, "bindings")
    policies = service_of(services, "group_policies")
    group_meta = service_of(services, "group_meta")
    # 机器人实例清单（只含 id / 类型 / appid / 备注 —— 机密一律不进响应）。
    instances = list_platform_instances(services.get("context"))
    enabled_ids = _enabled_platform_ids(services.get("settings"))
    meta_map: dict[str, dict[str, Any]] = {}
    if group_meta is not None:
        snapshotter = getattr(group_meta, "snapshot", None)
        if callable(snapshotter):
            try:
                meta_map = dict(await snapshotter())
            except Exception:
                # 取不到快照时退回「未知」，不阻断群列表本身
                meta_map = {}
    rows: list[dict[str, Any]] = []

    records = []
    if bindings is not None:
        lister = getattr(bindings, "list_records", None)
        if callable(lister):
            try:
                records = list(await lister())
            except Exception:
                records = []

    # 先数每个群**当前生效中**的绑定条数 —— 同一个群绑了两遍时 > 1。
    # 用 bound 计数（不是全部记录）：已撤销的历史行不构成"重复绑定"。
    bound_counts: dict[str, int] = {}
    for record in records:
        if str(record.get("status") or "") != STATUS_BOUND:
            continue
        ref = str(record.get("group_ref") or "")
        if ref:
            bound_counts[ref] = bound_counts.get(ref, 0) + 1

    now = time.time()
    #: 全部群的名单**一次读完**（群表可能几十行）；读失败一律空表，群表照常显示。
    group_admins_map: dict[str, list[str]] = {}
    store = service_of(services, "store")
    lister = getattr(store, "list_all_group_admins", None) if store is not None else None
    if callable(lister):
        try:
            group_admins_map = dict(await lister() or {})
        except Exception:
            group_admins_map = {}
    for row in records:
        group_ref = str(row.get("group_ref") or "")
        overrides: dict[str, Any] = {}
        if policies is not None and group_ref:
            getter = getattr(policies, "overrides", None)
            if callable(getter):
                try:
                    overrides = dict(getter(group_ref))
                except Exception:
                    overrides = {}
        declared = str(row.get("declared_no") or "")
        status = str(row.get("status") or "")
        expires_at = row.get("expires_at")
        # -- 群资料（从 QQ 开放平台取到的群名/接收设置等）---------------------
        # 只有落到具体群的记录才可能有资料；待绑定记录没有 group_ref。
        meta = meta_map.get(group_ref) if group_ref else None
        meta_view = describe_meta(group_meta, meta)
        meta_name = str((meta or {}).get("name") or "")
        meta_role = str((meta or {}).get("member_role") or "")
        binding_count = bound_counts.get(group_ref, 1) if group_ref else 1
        row_platform = str(row.get("platform_id") or "")
        rows.append(
            {
                # 撤销用的稳定标识（库主键）。**不是**凭据：没有明文码就用不了。
                "record_id": str(row.get("code_hash") or ""),
                "label": str(row.get("label") or ""),
                # -- 这条绑定属于哪个机器人实例 ------------------------------
                # 空串 = 历史记录 / 消费时没拿到实例 id。界面必须如实显示
                # 「未知（历史记录）」，**不猜**。
                "platform_id": row_platform,
                "platform_label": label_of(instances, row_platform),
                # ⚠️ 自填群号**未经验证**，界面必须标注，且不得用于身份判断
                "declared_no": declared,
                "declared_no_verified": False,
                # 完整群标识（2026-10-05）。
                #
                # ⚠️ 本次顺带修一个**已存在的真 bug**：这里原先只给
                # ``group_ref_short``（前 8…后 4），**没有完整的 group_ref**，
                # 而前端有 5 处直接用 ``g.group_ref``（其中一处拿它当
                # ``<option value>``）—— 那些地方一直拿到 ``undefined``：
                # 群选择框的取值是空的。之前没人发现，是因为截断的短串
                # "看起来像那么回事"，把空值掩盖了。
                "group_ref": group_ref,
                "group_ref_known": bool(group_ref),
                "status": status,
                "status_label": STATUS_LABELS.get(status, status or "未知"),
                "expires_at": expires_at,
                # 只对还没用掉的码有意义：过期的码已经不可能绑定成功
                "expired": bool(
                    status == STATUS_PENDING
                    and float(expires_at or 0) < now
                ),
                "overrides": {k: render_value(v) for k, v in overrides.items()},
                # -- 群配置（每群一份）--------------------------------------
                #: 只有**落到具体群**的记录才能配置；待绑定记录还没有 group_ref。
                "can_configure": bool(group_ref),
                "configured": _is_configured(policies, group_ref),
                #: 字段清单由后端给出，**面板不硬编码字段名**（零硬编码约定）。
                "config_fields": _config_fields(policies, group_ref),
                # -- 「哪一套生效」的答案（同群多条时才有意义）----------------
                #: 该群当前生效中的绑定条数（待绑定/无群标识的记录算 1）。
                "binding_count": binding_count,
                #: 配置归属说明 —— 每个群都给，人话可读。
                "config_note": _config_note(group_ref, binding_count),
                #: 同一个群绑了不止一遍时的如实提示；正常群为空串。
                "duplicate_hint": _duplicate_hint(binding_count),
                "created_at": row.get("created_at"),
                "bound_at": row.get("bound_at"),
                # -- 群资料（新增，不影响上面任何字段的含义）----------------
                "name": meta_name,
                "name_known": bool(meta_name),
                "member_num": int((meta or {}).get("member_num") or 0),
                "recv_msg_setting": str((meta or {}).get("recv_msg_setting") or ""),
                "recv_msg_hint": meta_view["recv_hint"],
                "member_role": meta_role,
                "member_role_label": member_role_label(meta_role),
                "meta_code": meta_view["code"],
                "meta_hint": meta_view["hint"],
                "meta_updated_at": float((meta or {}).get("updated_at") or 0),
                # 只有落到具体群才可能取资料；待绑定记录没有 group_ref
                "can_fetch_meta": bool(group_ref),
                # -- 本群管理员（只在本群生效）：明细由 group_admins/list 给 --
                "admin_refs": group_admins_map.get(group_ref, []) if group_ref else [],
                "admin_count": len(group_admins_map.get(group_ref, [])) if group_ref else 0,
            }
        )
    _globals = global_admins(services)
    return {
        "groups": rows,
        "count": len(rows),
        # -- 「生效的机器人」区块所需的数据 --------------------------------
        # 面板据此渲染勾选框、并在"一个都没启用"时给出红色警告。
        # ⚠️ 清单里只有 id / type / appid / description —— 机密（secret /
        # app_secret / token）**结构上**不可能出现在这里（见 platform_instances）。
        "platform_instances": instances,
        "enabled_platform_ids": enabled_ids,
        "instance_count": len(instances),
        #: AstrBot 里不止一个 qq_official 实例时才在群表显示「机器人」列 ——
        #: 单实例加一列是纯噪声（每一行都相同）。
        "multi_instance": len(instances) > 1,
        #: 一个都没启用时为真 —— 面板据此给出醒目的红色警告。
        "platform_scope_empty": not enabled_ids,
        # 新群默认模板的字段清单（含当前模板值）—— 面板在群表上方渲染它，
        # 与群配置表单**同一套字段**：都来自后端，前端不硬编码字段名。
        "template_fields": panel_fields(policies),
        # 平台能给什么：审核**能读到**的字段（不是我们支持的动作）
        "message_capabilities": message_capabilities(),
        # 平台**给不到**的东西，连同原因
        "unavailable_capabilities": unavailable_capabilities(),
        # -- 本群管理员（v0.67.0）--------------------------------------------
        #: 全局名单 = **所有群都认**的那一份（``admin_ids``）。
        "global_admins": _globals,
        "global_admin_count": len(_globals),
        "max_group_admins": group_admin_max_of(services),
    }

__all__ = [
    "GROUP_ADMIN_MAX_HARD",
    "MAX_GROUP_ADMINS",
    "build_group_admins",
    "build_groups",
    "global_admins",
    "group_admin_max_of",
    "save_group_admins",
]
