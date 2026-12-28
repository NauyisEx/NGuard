"""一次性配置迁移：把**仍是旧默认值**的存量配置抬到新默认。

为什么必须有这一步（用户 2026-10-07 拍板选它）
----------------------------------------------
用户要求「首先调高消息审核字数上限」，于是我们把 schema 默认从 2000 抬到 4000、
审计总长从 4000 抬到 8000。但**改 schema 默认对已部署实例无效**：

``features/services_feature.py::_load_plugin_settings`` 的合并是
``merged = {**settings.as_dict(), **saved}`` —— ``plugin_settings`` 表里的
**存量值盖过** AstrBot 配置页与 schema 默认。老库里存着 ``= 2000`` / ``= 4000``，
所以升级后**实际生效的仍是 2000**。

这正是"配置看着生效、实际没有"—— 本项目最忌讳的假象。**只抬默认值不够，
必须把存量行也抬上去。**

三条硬性语义（缺一不可）
------------------------
1. **只抬"仍等于旧默认"的行** —— 用户手动设过 3000 / 1500 等自定义值的，
   **原样不动**。替用户顺手改配置是越界。
2. **没存过该键 ⇒ 不创建行、不动** —— 那种情况走 schema 新默认即可（本来就生效），
   凭空造一行反而会让"用户没设过"变成"用户设成了新默认"，丢失信息。
3. **标记的含义是"旧默认值已被抬过"，只在真的抬过时才写** —— 否则用户**故意**把值
   设回 2000 时下次重启又被抬回去，就成了"改不回去的配置"。
   ⚠️ 注意**不是**"跑过一次就写"：``store`` 初始化先于"把配置写进库"，全新安装时
   第一次跑**无键可抬**；若此处写了标记，之后才存进来的旧值会被**永久锁死**在旧默认
   （2026-10-07 端到端测出的真实缺陷）。标记写在既有的 ``kv`` 表里。

为什么单独一个文件
------------------
``infra/storage.py`` 已 709 行（本就超 400 预算），按项目纪律「逻辑膨胀要拆文件，
不抬预算」把迁移逻辑放这里；``storage.py`` 里只留"调用 + 一行注释"。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from core.log import get_logger

_log = get_logger()

__all__ = [
    "DEFAULT_BUMPS",
    "OCR_CONCURRENCY_MIGRATION_KEY",
    "SETTINGS_MIGRATION_KEY",
    "migrate_removed_settings",
    "migrate_settings_defaults",
    "migrate_moderation_actions",
    "REMOVED_SETTINGS_MARKER",
]

#: 一次性迁移的标记键（写在 ``kv`` 表）。含义："**旧默认值已经被抬过了**"，
#: 于是此后再遇到"值等于旧默认"也**不再动它**（用户改得回去）。
#: ⚠️ **只在真的抬过时才写**（无键可抬 / 值非旧默认时都不写）——
#: 否则全新安装的"先初始化、后存值"路径会被永久锁死在旧默认。
#: 名字带日期，便于日后排查"这条配置是哪次迁移留下的"。
SETTINGS_MIGRATION_KEY = "settings_defaults_bumped_2026_10"
OCR_CONCURRENCY_MIGRATION_KEY = "settings_defaults_bumped_ocr_concurrency_2026_12"

#: ``(配置键, 旧默认, 新默认)``。**只在"值仍等于旧默认"时才抬** —— 用户改过的不动。
#: 与 ``core/validator.py::Limits.max_text_chars`` / ``core/policy.py::max_text_chars``
#: 的新默认保持一致（那两处是"新装/未存过"时的兜底，本表是"存量行"的补救）。
DEFAULT_BUMPS: tuple[tuple[str, Any, Any], ...] = (
    ("advanced.limits_max_text_chars", 2000, 4000),
)


def _as_int(value: Any) -> int | None:
    """把库里的值规整成 int；不是整数返回 ``None``。

    为什么不用 ``== 旧默认`` 直接比：库里是 ``json.dumps`` 存的，正常写的是 ``2000``；
    但手改过库、或历史版本可能写成字符串 ``"2000"``。这里容忍数字字符串，
    但**绝不**把 ``None`` / ``"abc"`` 之类当成旧默认（那会误改用户的自定义值）。
    """
    if isinstance(value, bool):  # bool 是 int 子类，必须显式排除
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    return None


def _marker_exists(
    conn: sqlite3.Connection, marker: str = SETTINGS_MIGRATION_KEY
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM kv WHERE key = ?", (marker,)
    ).fetchone()
    return row is not None


def _write_marker(
    conn: sqlite3.Connection, marker: str = SETTINGS_MIGRATION_KEY
) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, '1')"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (marker,),
    )


def migrate_settings_defaults(conn: sqlite3.Connection) -> list[str]:
    """把存量配置里**仍是旧默认**的值抬到新默认。返回**实际被抬高的键**。

    ``kv`` 里的标记语义是"**我们已经把旧默认值抬过了**"，**不是**"我们跑过一次"。
    因此标记只在 ``bumped`` 非空时写 —— 见下方"为什么不能在无键可抬时写标记"。

    只改**值**、不建表 / 不加列 —— 因此调用点放在 ``_migrate`` 里（那里
    ``CREATE TABLE`` 已跑完，``plugin_settings`` / ``kv`` 两表必定存在）。

    为什么"无键可抬"时**不能**写标记（2026-10-07 端到端测出的真实缺陷）
    ------------------------------------------------------------------
    装配顺序是 ``on_startup("store")``（含 ``_migrate``）**先于**
    ``on_startup("plugin_settings")``（把配置写进库）。**全新安装**时：

    1. 空库 → ``initialize()`` → 此刻目标键**还不存在**；
    2. 之后 ``_load_plugin_settings`` 才把值存进去（可能是 AstrBot 配置页
       遗留的旧默认 2000 / 4000）；
    3. 下次 ``initialize()`` —— 若第 1 步已写标记，这里会跳过 ⇒
       **值永远停在 2000 / 4000**，"配置看着生效、实际没有"再次发生。

    所以"无键可抬"时必须**留待将来**（键存在且等于旧默认的那次启动）去处理。
    代价可忽略：无键时只是多两次 ``SELECT``。

    ⚠️ 已知边界（如实标注）：若用户把一个**自定义**值恰好改回旧默认
    （例如 3000 → 2000），而此前**从未发生过**抬升（无标记），则那次改回会在
    下次启动被抬到新默认。这是"无法区分『遗留旧默认』与『用户主动设成旧默认值』"
    的固有代价；一旦发生过一次抬升（写了标记），此后的改回都不再受影响。
    """
    ocr_bumped = _migrate_ocr_concurrency(conn)
    if _marker_exists(conn, SETTINGS_MIGRATION_KEY):
        # 旧默认批次已处理；OCR 并发度有独立标记，允许以后单独迁移。
        return ocr_bumped

    bumped: list[str] = []
    for key, old_default, new_default in DEFAULT_BUMPS:
        row = conn.execute(
            "SELECT value FROM plugin_settings WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            # 语义②：没存过 ⇒ 不建行、不动。走 schema 新默认即可，
            # 且**不写标记**（见上方"为什么无键可抬时不能写标记"）。
            continue
        try:
            stored = json.loads(row[0])
        except Exception:
            # 手改过库 / 非 JSON —— 跳过并留痕，绝不静默、也绝不改写用户的值。
            _log.warning(
                "[N-Guard] 配置迁移：键 %s 的值不是合法 JSON，已跳过（未改动）", key
            )
            continue
        if _as_int(stored) != old_default:
            # 语义①：用户设过自定义值（或已是新默认）⇒ 原样不动、也不写标记。
            continue
        conn.execute(
            "UPDATE plugin_settings SET value = ?, updated_at = updated_at WHERE key = ?",
            (json.dumps(new_default, ensure_ascii=False), key),
        )
        bumped.append(key)

    if bumped:
        # 标记**只在真的抬过时才写**：它的含义是"旧默认值已被抬过"，
        # 这正是"用户改回旧默认后不再被覆盖"（改得回去）的保证。
        _write_marker(conn)
        # 语义③的可视性要求：**逐条**写明"哪个键、从多少抬到多少、为什么"，
        # 且开头点明"这是插件自己干的、不是用户改的"。
        for key, old_default, new_default in DEFAULT_BUMPS:
            if key in bumped:
                _log.info(
                    "[N-Guard] 配置迁移（插件自动，非用户操作）：%s 仍为旧默认 %s，"
                    "已抬到 %s（用户自定义过的值不会被改动）",
                    key,
                    old_default,
                    new_default,
                )
    return [*bumped, *ocr_bumped]


def _migrate_ocr_concurrency(conn: sqlite3.Connection) -> list[str]:
    """把仍为旧默认 1 的 OCR 并发度迁到新默认 4；独立标记避免重跑。"""
    if _marker_exists(conn, OCR_CONCURRENCY_MIGRATION_KEY):
        return []
    key = "advanced.ocr_concurrency"
    row = conn.execute(
        "SELECT value FROM plugin_settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return []
    try:
        stored = json.loads(row[0])
    except Exception:
        _log.warning(
            "[N-Guard] 配置迁移：键 %s 的值不是合法 JSON，已跳过（未改动）", key
        )
        return []
    if _as_int(stored) != 1:
        return []
    conn.execute(
        "UPDATE plugin_settings SET value = ?, updated_at = updated_at WHERE key = ?",
        (json.dumps(4, ensure_ascii=False), key),
    )
    _write_marker(conn, OCR_CONCURRENCY_MIGRATION_KEY)
    _log.info(
        "[N-Guard] 配置迁移（插件自动，非用户操作）：%s 仍为旧默认 1，"
        "已提高到 4（用户自定义过的值不会被改动）",
        key,
    )
    return [key]


REMOVED_SETTINGS_MARKER = "removed_settings_cleanup_2026_12_v2"
REMOVED_SETTING_KEYS: tuple[str, ...] = (
    "advanced.group_admin_max", "advanced.members_max_rows",
    "advanced.raw_archive_max_rows", "advanced.judge_backfill_max_rows",
    "advanced.image_list_max_items", "image_phash_enable", "advanced.ocr_enable",
    "advanced.group_policy_enable", "advanced.group_binding_enable",
    "advanced.mute_hard_cap_seconds", "advanced.severity_image_black",
    "image_hash_max", "advanced.collect_max_audit_chars", "recall_context",
    "advanced.history_max_per_sender", "advanced.history_ttl_seconds",
    "advanced.image_phash_max_distance", "advanced.rules_regex_enabled",
    "advanced.rules_regex_patterns", "advanced.severity_regex",
    "advanced.judge_parallel_enabled", "advanced.judge_model_concurrency",
    "advanced.judge_concurrency_wait_ms",
)


def _decode(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "enable", "enabled"}


def _recall_scope(value: Any) -> str:
    token = str(value or "").strip().lower()
    return token if token in {"off", "designated", "window"} else "window"


def migrate_removed_settings(conn: sqlite3.Connection) -> None:
    """一次性清理已删除的设置，并把仍有意义的旧值迁移到新字段。"""
    if _marker_exists(conn, REMOVED_SETTINGS_MARKER):
        return

    # 1) 旧「送审文本总长」并入统一长度上限：取两者较大值，避免升级后收紧。
    limits_rows = dict(conn.execute(
        "SELECT key, value FROM plugin_settings WHERE key IN (?, ?)",
        ("advanced.limits_max_text_chars", "advanced.collect_max_audit_chars"),
    ).fetchall())
    if "advanced.collect_max_audit_chars" in limits_rows:
        try:
            legacy_total = max(64, int(_decode(limits_rows["advanced.collect_max_audit_chars"], 20000)))
        except (TypeError, ValueError):
            legacy_total = 20000
        try:
            current = max(64, int(_decode(limits_rows.get("advanced.limits_max_text_chars"), 20000)))
        except (TypeError, ValueError):
            current = 20000
        merged = max(current, legacy_total)
        conn.execute(
            "INSERT INTO plugin_settings(key, value, updated_at)"
            " VALUES (?, ?, strftime('%s','now'))"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            ("advanced.limits_max_text_chars", json.dumps(merged, ensure_ascii=False)),
        )

    # 2) 旧全局「图片感知哈希」关闭 → 下沉为现有图片表的关闭状态。
    phash_row = conn.execute(
        "SELECT value FROM plugin_settings WHERE key='image_phash_enable'"
    ).fetchone()
    if phash_row is not None and not _as_bool(_decode(phash_row[0], True)):
        conn.execute("UPDATE image_list_defs SET phash_enable=0")

    # 3) 旧布尔 + 范围合并成三态 scope（off / designated / window）。
    legacy_global = dict(conn.execute(
        "SELECT key, value FROM plugin_settings WHERE key IN (?, ?)",
        ("recall_context", "recall_context_scope"),
    ).fetchall())
    global_enabled = _as_bool(_decode(legacy_global.get("recall_context"), False))
    global_scope = _recall_scope(_decode(legacy_global.get("recall_context_scope"), "window"))
    template_row = conn.execute(
        "SELECT value FROM plugin_settings WHERE key='group_template'"
    ).fetchone()
    template = _decode(template_row[0], {}) if template_row is not None else {}
    if not isinstance(template, dict):
        template = {}
    template_had_recall = "recall_context" in template or "recall_context_scope" in template
    template_enabled = _as_bool(template.get("recall_context", global_enabled))
    template_scope = _recall_scope(template.get("recall_context_scope", global_scope))
    if legacy_global:
        conn.execute(
            "INSERT INTO plugin_settings(key, value, updated_at)"
            " VALUES ('recall_context_scope', ?, strftime('%s','now'))"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (json.dumps(global_scope if global_enabled else "off"),),
        )

    group_rows = conn.execute(
        "SELECT group_ref, field, value FROM group_policies"
        " WHERE field IN ('recall_context', 'recall_context_scope')"
    ).fetchall()
    grouped: dict[str, dict[str, Any]] = {}
    for group_ref, field, raw in group_rows:
        grouped.setdefault(str(group_ref), {})[str(field)] = _decode(raw)

    for group_ref, values in grouped.items():
        enabled = _as_bool(values["recall_context"]) if "recall_context" in values else template_enabled
        scope = _recall_scope(values.get("recall_context_scope", template_scope))
        merged_scope = scope if enabled else "off"
        conn.execute(
            "INSERT INTO group_policies(group_ref, field, value, updated_at)"
            " VALUES (?, 'recall_context_scope', ?, strftime('%s','now'))"
            " ON CONFLICT(group_ref, field) DO UPDATE SET value=excluded.value,"
            " updated_at=excluded.updated_at",
            (group_ref, merged_scope),
        )
        conn.execute(
            "DELETE FROM group_policies WHERE group_ref=? AND field='recall_context'",
            (group_ref,),
        )
    conn.execute("DELETE FROM group_policies WHERE field='recall_context'")

    if template_had_recall:
        template.pop("recall_context", None)
        template["recall_context_scope"] = template_scope if template_enabled else "off"
        conn.execute(
            "UPDATE plugin_settings SET value=?, updated_at=strftime('%s','now')"
            " WHERE key='group_template'",
            (json.dumps(template, ensure_ascii=False),),
        )

    # 4) 旧分群策略/群绑定功能门被显式关闭时，迁移为总开关关闭，避免升级后恢复审核。
    gate_rows = dict(conn.execute(
        "SELECT key, value FROM plugin_settings WHERE key IN (?, ?)",
        ("advanced.group_policy_enable", "advanced.group_binding_enable"),
    ).fetchall())
    if any(not _as_bool(_decode(value, True)) for value in gate_rows.values()):
        conn.execute(
            "INSERT INTO plugin_settings(key, value, updated_at)"
            " VALUES ('enabled', 'false', strftime('%s','now'))"
            " ON CONFLICT(key) DO UPDATE SET value='false', updated_at=excluded.updated_at"
        )
        _log.warning(
            "[N-Guard] 旧版「分群策略/群绑定」功能门曾被关闭，已迁移为总开关关闭，"
            "避免升级后自动启用审核。需要审核时请在设置中重新打开总开关。"
        )

    # 5) 删除所有已废弃键。
    placeholders = ",".join("?" for _ in REMOVED_SETTING_KEYS)
    conn.execute(
        f"DELETE FROM plugin_settings WHERE key IN ({placeholders})",
        REMOVED_SETTING_KEYS,
    )
    _write_marker(conn, REMOVED_SETTINGS_MARKER)
    conn.commit()


def migrate_moderation_actions(conn: sqlite3.Connection) -> None:
    """删除旧处置模式，保留原先的邮件通知，避免重新启用被遮蔽的普通处罚。

    分群的继承关系是群覆盖 → 模板 → 内置默认。旧全局模式只用于无群策略层的路径。
    在同一个事务中先写动作再删模式，只有该字段的群也必须保持「已配置」。
    """
    field = "enforcement_mode"
    settings = dict(conn.execute(
        "SELECT key, value FROM plugin_settings WHERE key IN (?, 'group_template')",
        (field,),
    ))

    def read_legacy_setting(raw: str) -> Any:
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            # 兼容早期纯文本枚举。损坏的模板保留原值，不能阻断整个插件启动。
            return raw

    def was_notify_only(value: Any) -> bool:
        return str(value or "").strip().lower() == "notify_only"

    template = read_legacy_setting(settings.get("group_template", "{}"))
    if not isinstance(template, dict):
        template = {}
    template_has_mode = field in template
    old_template_mode = template.pop(field, None)
    inherit_notify = was_notify_only(old_template_mode)
    old_actions = template.get("actions", "warn,recall,notify")
    if isinstance(old_actions, list):
        old_actions = ",".join(str(item) for item in old_actions)

    modes = dict(conn.execute(
        "SELECT group_ref, value FROM group_policies WHERE field = ?", (field,)
    ))
    if modes or inherit_notify:
        explicit = {row[0] for row in conn.execute(
            "SELECT group_ref FROM group_policies WHERE field = 'actions'"
        )}
        # 删除模式后已有其他覆盖项的普通群仍然跟随模板，不能把当前默认值写死。
        configured = {row[0] for row in conn.execute(
            "SELECT DISTINCT group_ref FROM group_policies WHERE field <> ?", (field,)
        )}
        changes = []
        for group in modes.keys() | (explicit if inherit_notify else set()):
            if was_notify_only(modes.get(group, old_template_mode)):
                changes.append((group, "notify"))
            elif group not in explicit and (inherit_notify or group not in configured):
                changes.append((group, str(old_actions)))
        conn.executemany(
            "INSERT INTO group_policies(group_ref,field,value,updated_at) "
            "VALUES (?, 'actions', ?, strftime('%s','now')) "
            "ON CONFLICT(group_ref,field) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            changes,
        )
        conn.execute("DELETE FROM group_policies WHERE field = ?", (field,))

    if template_has_mode:
        if inherit_notify:
            template["actions"] = "notify"
        conn.execute(
            "UPDATE plugin_settings SET value=? WHERE key='group_template'",
            (json.dumps(template, ensure_ascii=False),),
        )
    if field in settings:
        if was_notify_only(read_legacy_setting(settings[field])):
            conn.execute(
                "INSERT INTO plugin_settings(key, value) VALUES ('actions', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(["notify"]),),
            )
        conn.execute("DELETE FROM plugin_settings WHERE key = ?", (field,))
