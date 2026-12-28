"""面板「群成员」页 —— 按群浏览消息名录与免审名单成员，勾选即可批量设置。

用户 2026-10-05 的诉求
----------------------
> 「QQ机器人能直接获取群内所有群成员的信息吗。我现在想批量设置群成员免审，
>   挨个艾特人太麻烦。能不能给一个页面，给我单个群的批量群成员信息？
>   然后你直接从中点击选择，就可以设置这个人在该群的免审。」

本页列出插件从已到达的群消息中积累的成员。昵称与角色是最近一次
观察值，成员再次发言后更新，不代表平台当前实时状态。群成员完整名单和单人资料接口
受平台内邀权限限制。

页面做四件事
------------
1. **选群**（只列**有成员记录**的群，附人数）；
2. **列成员**：昵称 / 标识前缀 / 发言数 / 最近出现 / 群内角色 / **是否已免审**；
3. **勾选 → 批量加入或移出本群免审**（幂等，如实回报"加了几个、跳过几个"）；
4. 支持把**群主 / 管理员**一键筛出来（他们通常正是要免审的人）。

免审名单存在 ``group_policies`` 的 ``exempt_users`` 字段（按群），
本模块只负责**合并**与**如实回报**，不自己造一套存储。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Iterable, Mapping, Sequence

from core import keys
from core.log import get_logger
from core.models import (
    PROFILE_SOURCE_GROUP_MESSAGE,
    PROFILE_SOURCE_QQ_GROUP_MESSAGE,
    ROLE_SOURCE_GROUP_MESSAGE,
    ROLE_SOURCE_QQ_GROUP_MESSAGE,
)
from core.sanitize import (
    sanitize_avatar_url, sanitize_member_ref, sanitize_member_role_filter, sanitize_text,
)
#: 群标识 → 可读名（备注/平台群名）。与 images / violations / ops 三个视图**共用同一份**
#: （定义在 ``webui_view_common`` —— 那里是本项目的"共享视图助手"之家）。
from features.webui_view_common import group_name_maps

_log = get_logger()

#: 一页最多列出多少成员。
MAX_PAGE = 500

#: 一次最多批量操作多少人 / 免审名单保存长度（可在设置的高级项调整）。
MAX_BATCH = 500
MAX_EXEMPT_CHARS = 4000

# Read-only filtering also supports legacy lists grown by repeated group
# commands, whose size predates the panel's 4,000-character write guard.
MAX_EXEMPT_READ_CHARS = 1_000_000
MAX_EXEMPT_READ_REFS = 50_000

NOTICE = (
    "当前名录按到达的群消息积累，显示最近观测到的昵称、头像与角色。"
    "成员发言后资料更新，不保证实时。平台完整成员名单和单人资料接口受内邀权限限制。"
)

#: 群内角色 → 人话。
ROLE_LABELS: Mapping[str, str] = {
    "owner": "群主",
    "admin": "管理员",
    "member": "成员",
    "unknown": "未知",
}

_OBSERVATION_SOURCES = {
    PROFILE_SOURCE_QQ_GROUP_MESSAGE: "QQ群消息中的发送者资料",
    PROFILE_SOURCE_GROUP_MESSAGE: "收到的群消息发送者资料",
    ROLE_SOURCE_QQ_GROUP_MESSAGE: "QQ群消息中的发送者角色",
    ROLE_SOURCE_GROUP_MESSAGE: "群消息适配器提供的角色",
}


def _observed_at(value: Any) -> float:
    if type(value) not in {int, float} and not (isinstance(value, str) and len(value) <= 64):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) and 0 < result <= time.time() + 300 else 0.0


def _member_row(record: Mapping[str, Any], exempt: set[str] | None) -> dict[str, Any]:
    """投影成员资料，历史记录缺字段时仍保留其原有展示值。"""
    try:
        record = {key: record.get(key) for key in (
            "platform_id", "sender_ref", "sender_name", "member_nickname", "sender_avatar",
            "last_role", "profile_source", "role_source", "profile_observed_at",
            "role_observed_at", "profile_message_at", "role_message_at",
            "messages", "first_seen", "last_seen",
        )}
    except Exception:
        record = {}
    sender_ref = sanitize_member_ref(record.get("sender_ref"))
    role_value = record.get("last_role")
    role = role_value if isinstance(role_value, str) and role_value in ROLE_LABELS else ""
    nickname = sanitize_text(record.get("member_nickname"), max_len=64)
    avatar = sanitize_avatar_url(record.get("sender_avatar"))
    profile_source = record.get("profile_source")
    profile_source = profile_source if isinstance(profile_source, str) and profile_source in {
        PROFILE_SOURCE_GROUP_MESSAGE, PROFILE_SOURCE_QQ_GROUP_MESSAGE,
    } else ""
    role_source = record.get("role_source")
    role_source = role_source if isinstance(role_source, str) and role_source in {
        ROLE_SOURCE_GROUP_MESSAGE, ROLE_SOURCE_QQ_GROUP_MESSAGE,
    } else ""
    profile_at = _observed_at(record.get("profile_observed_at")) if profile_source else 0.0
    role_at = _observed_at(record.get("role_observed_at")) if role_source else 0.0
    unobserved = record.get("platform_id") == "" and not any(
        record.get(key) for key in ("messages", "first_seen", "last_seen")
    )
    return {
        "sender_ref": sender_ref,
        "sender_name": nickname or sanitize_text(record.get("sender_name"), max_len=64),
        "member_nickname": nickname,
        "sender_avatar": avatar,
        "avatar_available": bool(avatar),
        "profile_observed_at": profile_at,
        "profile_message_at": _observed_at(record.get("profile_message_at")),
        "profile_source": profile_source if profile_source in _OBSERVATION_SOURCES else "",
        "profile_source_label": _OBSERVATION_SOURCES.get(profile_source, "历史记录，来源未记录"),
        "last_role": role,
        "role_label": ROLE_LABELS.get(role, "未知"),
        "role_observed_at": role_at,
        "role_message_at": _observed_at(record.get("role_message_at")),
        "role_source": role_source if role_source in _OBSERVATION_SOURCES else "",
        "role_source_label": _OBSERVATION_SOURCES.get(role_source, "历史记录，来源未记录"),
        "observation_status": "unobserved" if unobserved else ("last_observed" if profile_at or role_at else "legacy"),
        "messages": _int(record.get("messages"), 0),
        "first_seen": _observed_at(record.get("first_seen")),
        "last_seen": _observed_at(record.get("last_seen")),
        "exempt": None if exempt is None else sender_ref in exempt,
    }


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def _int(value: Any, default: int, *, minimum: int = 0, maximum: int = 10**9) -> int:
    try:
        if type(value) is not int and not (isinstance(value, str) and len(value) <= 32):
            return default
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _exempt_limits(services: Mapping[str, Any]) -> tuple[int, int]:
    """读取高级设置里的免审名单人数与文本长度上限。"""
    settings = _service(services, "settings")
    limit, max_chars = MAX_BATCH, MAX_EXEMPT_CHARS
    getter = getattr(settings, "get_int", None)
    if callable(getter):
        try:
            limit = int(getter(keys.ADV_EXEMPT_USERS_LIMIT, MAX_BATCH, minimum=1))
            max_chars = int(getter(keys.ADV_EXEMPT_USERS_MAX_CHARS, MAX_EXEMPT_CHARS, minimum=64))
        except Exception:
            limit, max_chars = MAX_BATCH, MAX_EXEMPT_CHARS
    return max(1, limit), max(64, max_chars)


def _split_exempt(
    raw: Any, *, max_refs: int = MAX_EXEMPT_READ_REFS,
    max_chars: int = MAX_EXEMPT_READ_CHARS,
) -> tuple[list[str], bool]:
    """把 ``exempt_users`` 字段解析成标识列表。

    字段是**逗号分隔的文本**（见 ``infra/groupfields._parse_members``）。
    这里同时容忍中文逗号与空白 —— 手工填过的人很可能用中文逗号。
    """
    if raw is None:
        return [], False
    if isinstance(raw, (list, tuple)):
        if len(raw) > max_refs:
            return [], True
        items: Iterable[Any] = raw
    elif isinstance(raw, str) and len(raw) <= max_chars:
        items = (match.group(0) for match in re.finditer(r"[^,;，；\n]+", raw))
    elif isinstance(raw, str):
        return [], True
    else:
        return [], True
    out: list[str] = []
    malformed = False
    item_count = 0
    for item in items:
        item_count += 1
        if item_count > max_refs:
            return [], True
        if not isinstance(item, str) or len(item) > 128:
            malformed = True
            continue
        token = item.strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token) is None:
            if token:
                malformed = True
            continue
        if token and token not in out:
            out.append(token)
            if len(out) > max_refs:
                return [], True
    return out, malformed


async def _exempt_state(
    services: Mapping[str, Any], group_ref: str
) -> tuple[list[str], str]:
    """取本群免审名单，并将畸形/超限输入显式报告给调用方。"""
    layer = _service(services, "group_policies")
    if layer is None:
        return [], "免审名单配置服务未装配，无法确认名单状态。"
    try:
        getter = getattr(layer, "overrides", None)
        if not callable(getter):
            return [], "免审名单读取服务不可用，无法确认名单状态。"
        overrides = getter(group_ref)
    except Exception as exc:
        _log.warning("[N-Guard] 读取本群配置失败：%s", type(exc).__name__)
        return [], "免审名单读取失败，无法确认名单状态。"
    if not isinstance(overrides, Mapping):
        return [], "免审名单数据格式异常，无法确认名单状态。"
    member_limit, char_limit = _exempt_limits(services)
    exempt, malformed = _split_exempt(
        overrides.get("exempt_users"),
        max_refs=max(MAX_EXEMPT_READ_REFS, member_limit),
        max_chars=max(MAX_EXEMPT_READ_CHARS, char_limit),
    )
    if malformed:
        return [], "免审名单含格式异常或超出安全读取上限的数据，筛选与批量写入已暂停。"
    return exempt, ""


async def build_members_page(
    services: Mapping[str, Any],
    *,
    group_ref: str = "",
    limit: int = 200,
    offset: int = 0,
    query: str = "",
    role: str = "",
) -> dict[str, Any]:
    """按群列出消息名录/免审成员（含状态）+ 可选群清单与边界说明。"""
    registry = _service(services, "members")
    base: dict[str, Any] = {
        "ready": registry is not None,
        "rows": [],
        "count": 0,
        "groups": [],
        "exempt": [],
        "notice": NOTICE,
        "role_labels": dict(ROLE_LABELS),
        "is_realtime": False,
        "observation_notice": "资料与角色按最新消息证据记录，延迟到达的旧消息不会回滚已有资料。",
    }
    if registry is None:
        base["error"] = "群成员名录服务未装配（插件可能未启用对应功能）"
        return base

    wanted = "exempt" if type(role) is str and len(role) <= 16 and role.strip().casefold() == "exempt" else sanitize_member_role_filter(role)
    if wanted is None:
        base["error"] = "成员筛选无效，请选择角色或免审成员。"
        return base

    #: 群标识 → 备注/群名（**只取一次**，下面两处 `_group_rows` 共用）。
    labels, names = await group_name_maps(services)

    stats = registry.stats() if hasattr(registry, "stats") else {}
    base["enabled"] = bool(stats.get("enabled", True))
    #: 存储不可用 → 名录只活在内存里、重启即丢。**必须说出来**，
    #: 否则用户会以为"列表在慢慢长，说明在工作"，而其实重启后一场空。
    base["degraded"] = bool(stats.get("degraded"))
    base["pending"] = _int(stats.get("pending"), 0)

    group = str(group_ref or "").strip()
    if not group:
        # 没选群：只回群清单，让用户先挑一个（避免"给全部群的成员"那种巨大响应）
        base["groups"] = _group_rows(await registry.groups(), labels=labels, names=names)
        return base

    exempt, exempt_warning = await _exempt_state(services, group)
    exempt_set = set(exempt)
    role_options = {"refs": exempt} if wanted == "exempt" else ({"role": wanted} if wanted else {})
    rows = await registry.members(
        group_ref=group, limit=_int(limit, 200, minimum=1, maximum=MAX_PAGE),
        offset=_int(offset, 0), query=str(query or "").strip(),
        **role_options,
    )

    base.update(
        {
            "groups": _group_rows(await registry.groups(), labels=labels, names=names),
            "group_ref": group,
            "rows": [_member_row(r, None if exempt_warning else exempt_set)
                     for r in rows if isinstance(r, Mapping)],
            "count": await registry.count(
                group_ref=group, query=str(query or "").strip(), **role_options,
            ),
            "exempt": exempt,
            "exempt_count": None if exempt_warning else len(exempt),
            "exempt_warning": exempt_warning,
            #: 免审名单的真实字段长度 —— 前端据此提示"快满了"
            "exempt_chars": None if exempt_warning else len(",".join(exempt)),
            "exempt_max_chars": _exempt_limits(services)[1],
            "offset": _int(offset, 0),
            "limit": _int(limit, 200, minimum=1, maximum=MAX_PAGE),
            "role_filter": wanted,
        }
    )
    if exempt_warning and wanted == "exempt":
        base["error"] = exempt_warning
        base["rows"] = []
        base["count"] = None
        return base
    return base


def _group_rows(
    groups: Sequence[Mapping[str, Any]],
    *,
    labels: Mapping[str, str] | None = None,
    names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    label_map = labels or {}
    name_map = names or {}
    known_groups = {
        g.get("group_ref"): g for g in (groups or ())
        if isinstance(g, Mapping) and sanitize_member_ref(g.get("group_ref"))
    }
    for ref in label_map:
        if sanitize_member_ref(ref):
            known_groups.setdefault(ref, {"group_ref": ref, "count": 0, "last_ts": 0})
    for ref in name_map:
        if ref in known_groups and sanitize_member_ref(ref):
            known_groups.setdefault(ref, {"group_ref": ref, "count": 0, "last_ts": 0})
    return [
        {
            #: 完整群标识 —— 面板要能**直接复制**去配置（见 rows 里的说明）。
            "group_ref": g.get("group_ref"),
            "count": _int(g.get("count"), 0),
            "last_ts": g.get("last_ts"),
            #: 备注/平台群名 —— 前端下拉**优先**显示；取不到留空串由前端兜底。
            "label": label_map.get(str(g.get("group_ref") or ""), ""),
            "name": name_map.get(str(g.get("group_ref") or ""), ""),
        }
        for g in known_groups.values()
    ]


# ---------------------------------------------------------------------------
# 批量设置免审
# ---------------------------------------------------------------------------


async def set_exempt(
    services: Mapping[str, Any],
    *,
    group_ref: str,
    refs: Sequence[str],
    action: str = "add",
    remove: Sequence[str] = (),
) -> dict[str, Any]:
    """批量**加入**或**移出**本群免审名单。

    ``action``：``add``（把 ``refs`` 加进去）/ ``remove``（把 ``refs`` 移出去）/
    ``set``（用 ``refs`` **替换**整个名单）。

    返回体如实汇报四件事，**一个都不能含糊**：
    ``added`` / ``removed`` / ``skipped``（已经是那个状态、本次没动）/ ``exempt``（写入后的完整名单）。

    为什么 ``skipped`` 要单独报：勾了 10 个人、其中 7 个本来就免审时，
    只说"成功"会让人以为新加了 10 个。**"没变"也是一种结果，必须说清**。
    """
    group = str(group_ref or "").strip()
    if not group:
        return {"ok": False, "error": "缺少 group_ref（要设置哪个群）"}

    action_key = str(action or "add").strip().lower()
    if action_key not in ("add", "remove", "set"):
        return {"ok": False, "error": f"未知操作：{action!r}（可用 add / remove / set）"}

    clean: list[str] = []
    for item in refs or ():
        token = str(item or "").strip()
        if token and token not in clean:
            clean.append(token)
    member_limit, char_limit = _exempt_limits(services)
    if len(clean) > member_limit:
        return {
            "ok": False,
            "error": f"一次最多操作 {member_limit} 人（本次 {len(clean)} 人）",
            "hint": "请分批操作，或到「设置 → 高级」调大免审名单人数上限。",
        }
    if action_key in ("add", "remove") and not clean:
        return {"ok": False, "error": "没有选中任何成员"}

    layer = _service(services, "group_policies")
    if layer is None:
        return {"ok": False, "error": "分群配置服务未装配（无法保存免审名单）"}

    current, exempt_warning = await _exempt_state(services, group)
    if exempt_warning:
        return {"ok": False, "error": exempt_warning}
    before = list(current)

    if action_key == "set":
        new_list = list(clean)
    elif action_key == "add":
        new_list = list(current)
        for token in clean:
            if token not in new_list:
                new_list.append(token)
    else:  # remove
        drop = set(clean) | {str(x or "").strip() for x in (remove or ()) if str(x or "").strip()}
        new_list = [token for token in current if token not in drop]

    if len(new_list) > member_limit:
        return {
            "ok": False,
            "error": f"免审名单会超出上限（{len(new_list)} > {member_limit}）",
            "hint": "请减少人数，或到「设置 → 高级」调大免审名单人数上限。",
        }
    joined = ",".join(new_list)
    if len(joined) > char_limit:
        return {
            "ok": False,
            "error": f"免审名单太长（{len(joined)} 字 > {char_limit} 字上限）",
            "hint": "请减少名单或到「设置 → 高级」调大免审名单字符上限。",
        }

    added = [t for t in new_list if t not in before]
    removed = [t for t in before if t not in new_list]
    skipped = [t for t in clean if t in before] if action_key == "add" else []

    # ⚠️ 方法名必须是 ``set_many`` —— 这是 ``infra.grouppolicy.GroupPolicyService``
    # **真实存在**的那个。这里原先写的是 ``set_overrides``，**那个方法根本不存在**：
    # ``getattr(..., "set_overrides", None)`` 恒为 None ⇒ 面板「批量设免审」
    # **在生产环境里永远回"分群配置服务不支持写入"**，勾选再点保存一次都没成功过。
    #
    # 为什么测试没抓到（2026-10-05 才发现）：e2e 的 ``FakePolicyLayer``
    # **替身里自己写了 ``set_overrides``** —— 替身比真实实现"更宽容"，
    # 于是测试全绿、产品全坏。**替身必须照抄真实实现的方法名**，
    # 否则测的是替身，不是产品（同类教训：替身还曾把 ``overrides`` 的
    # 返回类型写成原始 CSV，而不是解析后的 list）。
    setter = getattr(layer, "set_many", None)
    if not callable(setter):
        return {"ok": False, "error": "分群配置服务不支持写入"}

    try:
        saved, errors = await setter(group, {"exempt_users": joined})
    except Exception as exc:
        return {"ok": False, "error": f"保存失败：{type(exc).__name__}"}

    if not saved:
        reason = ""
        if isinstance(errors, dict):
            reason = str(errors.get("exempt_users") or "")
        return {
            "ok": False,
            "error": "免审名单未写入" + (f"：{reason}" if reason else ""),
            "hint": "请检查该群是否已开启「分群配置」（设置 → 群绑定与面板）。",
        }

    return {
        "ok": True,
        "action": action_key,
        "group_ref": group,
        "added": added,
        "removed": removed,
        "skipped": skipped,
        "before_count": len(before),
        "after_count": len(new_list),
        "exempt": new_list,
    }


__all__ = [
    "MAX_BATCH",
    "MAX_EXEMPT_CHARS",
    "MAX_PAGE",
    "NOTICE",
    "ROLE_LABELS",
    "build_members_page",
    "set_exempt",
]
