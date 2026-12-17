"""面板「图片黑名单」**分表管理**：表 / 条目 / 批量导入 / 导出。

与文字词表**刻意同构**（`features/webui_wordlists_*.py`）：路由命名、回包形状、
两步导入（预演 → 落库）都照它做。理由很具体 —— 用户要的就是「照着文字黑名单
的功能，把图片黑名单重做一遍」，两边形状一致，前端才能共用一套渲染逻辑，
人也不用学两套。

图片与文字**唯一的实质区别**（用户原话）
----------------------------------------
「图片不像文字可以手输，图片只能传上去，让我们的插件自己进行哈希运算。」
⇒ 导入的输入是**文件本体**（base64），哈希由我们在服务端算；落库那一步收的是
**算好的哈希**，不是文件 —— 这样"预演"与"落库"看到的是同一批数据，
不会因为二次上传/重算而产生漂移。

两条必须写死的纪律
------------------
1. **预演必须能落库**：预演返回的每条都带 ``hash`` 与 ``phash``，前端原样提交即可；
   若预演只给"看起来会成功"，落库再算一次 —— 两次算不一致时用户无从判断。
2. **数量必须如实**：``new`` / ``duplicate`` / ``invalid`` / ``full`` 分开报；
   "导入了 20 张实际只进去 3 张"而只回一个 ok，是本项目最忌讳的静默少做。

安全边界
--------
* 单张图体积上限沿用上传口那条（8MB），**在 base64 解码之前**先按字符串长度拦；
* 单次请求最多 :data:`MAX_IMPORT_FILES` 个文件，超了**告诉用户该分几批**，
  不做"默默只处理前 N 个"；
* 内置表**不许删**（删了命令就没落点了），改名也不许（名字是稳定锚）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any, Mapping

from core.log import get_logger
from features.webui_filter import int_param
from features.webui_image_actions import (
    MAX_UPLOAD_B64_CHARS,
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_MB,
    _decode_b64,
    _extract_payload,
    _strip_b64_whitespace,
)
from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param, query_param
from features.webui_view_common import group_display_name, group_name_maps
from features.webui_views import configured_groups
from infra.imagecache import normalize_hash
from infra.storage_imagelists import delete_block_reason
from infra.storage_hashes import MAX_NOTE_CHARS

_log = get_logger()

#: 单次导入最多几个文件。
#:
#: 为什么要有：一次请求几十张图会把 base64 全解进内存（每张最多 8MB）。
#: 20 张 × 8MB ≈ 160MB 峰值，已经是这个插件能接受的上限；
#: 超了要**明确告诉用户分几批**，而不是"默默只处理前 20 个"。
MAX_IMPORT_FILES = 20

#: 每张表最多列出多少条（导出时没有这个上限，走分页累加）。
MAX_ITEMS_PAGE = 500

#: 可被「表设置」修改的字段（白名单）。**不接受任意列名** —— 那是注入面。
_EDITABLE = (
    "force", "recall", "warn", "notify", "mute", "mute_seconds",
    "escalate_llm", "severity", "enabled", "phash_max_distance", "phash_enable",
)

_BOOL_FIELDS = frozenset(
    {"force", "recall", "warn", "notify", "mute", "escalate_llm", "enabled",
     "phash_enable"}
)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _short(digest: str, keep: int = 10) -> str:
    """给人看的短哈希（中间省略）。**给接口用的走 ``hash_prefix``**。"""
    token = str(digest or "")
    if len(token) <= keep * 2:
        return token
    return token[:keep] + "…" + token[-4:]


def _safe_filename(name: str, fallback: str = "图片黑名单") -> str:
    """导出文件名：去掉路径分隔符与 Windows 保留字符。"""
    token = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "")).strip(" ._")
    return token or fallback


def _phash_of(raw: bytes) -> tuple[str, str]:
    """算感知指纹。返回 ``(指纹, 备注)``；算不出时指纹为空、备注说明原因。

    ⚠️ 这**不是准入校验**：算不出（缺 Pillow / 解码失败 / 指纹不稳）就如实退回
    精确哈希，条目照收 —— 降级 ≠ 失败。与上传口的行为必须一致，否则"同一张图
    走面板上传能进、走批量导入被拒"会让人无法理解。
    """
    try:
        from infra import perceptual
    except Exception as exc:  # noqa: BLE001
        return "", "error:%s" % type(exc).__name__
    try:
        if not perceptual.available():
            return "", "missing_pillow"
        probe, stability = perceptual.analyze(raw)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 计算感知指纹失败（本条只按精确哈希）：%s", type(exc).__name__)
        return "", "error:%s" % type(exc).__name__
    if not probe:
        return "", "unreadable"
    if stability > perceptual.DEFAULT_MAX_UNSTABLE:
        # 低信息量图（纯色/大片纯色）的指纹不可靠，宁可**不写**并说清。
        return "", "unstable"
    return probe, ""


async def _existing_hashes(store: Any, list_id: int, cap: int) -> set[str]:
    """读出这张表里**已有**的哈希（用于判重复）。

    ``cap`` 是保护上限：读到上限就停，并在调用方如实说"重复判定可能不完整"。
    这里刻意不静默：宁可承认"没比全"，也不要给出一个看起来精确的结论。
    """
    seen: set[str] = set()
    offset = 0
    while offset < cap:
        page = await store.list_image_items(list_id, limit=MAX_ITEMS_PAGE, offset=offset)
        if not page:
            break
        for row in page:
            token = str(row.get("hash") or "")
            if token:
                seen.add(token)
        if len(page) < MAX_ITEMS_PAGE:
            break
        offset += MAX_ITEMS_PAGE
    return seen


def build_imagelist_handlers(
    services: Mapping[str, Any],
    *,
    param: Any = None,
) -> dict[str, Any]:
    """构造图片黑名单分表页的全部 handler（路由名 → 协程函数）。"""
    get_param = param or query_param

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        return pick_param(kw, name, default, get_param=get_param)

    def _store() -> Any:
        return services.get("store")

    def _max_items() -> int:
        """每表条目上限（配置项）。读不到返回 0 = 不限。"""
        from core import keys

        settings = services.get("settings")
        getter = getattr(settings, "get_int", None)
        if not callable(getter):
            return 0
        try:
            return max(0, int(getter(keys.ADV_IMAGE_LIST_MAX_ITEMS, 0, minimum=0)))
        except Exception:  # noqa: BLE001
            return 0

    # -- 只读 ---------------------------------------------------------------

    async def lists(**_kw: Any) -> Any:
        """全部图片黑名单表（含条目数 / 生效群 / 后果）。"""
        store = _store()
        if store is None or not bool(getattr(store, "ready", False)):
            return json_ok({"ready": False, "lists": [], "count": 0,
                            "message": "存储未就绪"})
        try:
            defs = list(await store.list_image_lists())
        except Exception as exc:  # noqa: BLE001
            return json_err(f"读取图片黑名单表失败：{type(exc).__name__}")
        out: list[dict[str, Any]] = []
        for item in defs:
            list_id = int(item.get("id") or 0)
            targets = await store.image_list_targets_of(list_id)
            count = await store.count_image_items(list_id)
            row = dict(item)
            row["targets"] = list(targets)
            row["target_count"] = len(targets)
            row["item_count"] = int(count)
            #: 能不能删 / 为什么不能删，**后端算好**：前端只负责按它摆按钮，
            #: 不重复实现一遍规则（重复就是两份判据）。
            row["delete_blocked"] = delete_block_reason(item)
            row["deletable"] = not row["delete_blocked"]
            out.append(row)
        #: ★ 2026-10-22：带上「已配置的群」—— 面板的「生效范围」改成**勾选群聊**
        #: （用户原话：为什么要让用户自己填群 ID，而不是打勾勾选群聊呢）。
        #: 与词表页**同一个来源**（`configured_groups`），群名口径不会漂。
        groups = await configured_groups(services)
        return json_ok({"ready": True, "lists": out, "count": len(out),
                        "groups": groups, "max_items": _max_items()})

    async def items(**kw: Any) -> Any:
        """某张表的条目（分页）。"""
        store = _store()
        list_id = _as_int(_pick(kw, "list_id", 0), 0)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        offset = int_param(_pick(kw, "offset", 0), 0, minimum=0)
        limit = int_param(_pick(kw, "limit", 100), 100, minimum=1, maximum=MAX_ITEMS_PAGE)
        try:
            definition = await store.get_image_list(list_id)
            if not definition:
                return json_err("这张表不存在（可能刚被删掉）", 404)
            total = await store.count_image_items(list_id)
            rows = await store.list_image_items(list_id, limit=limit, offset=offset)
        except Exception as exc:  # noqa: BLE001
            return json_err(f"读取条目失败：{type(exc).__name__}", 503)
        #: 群标识 → 可读名。**后端翻好再给前端**（各页各写一遍必然漂移；
        #: 而且"让用户对着一串 openid 做决策"是本项目反复踩过的坑）。
        labels, names = await group_name_maps(services)
        entries = []
        for row in rows:
            digest = str(row.get("hash") or "")
            source_ref = str(row.get("source_ref") or "")
            entries.append({
                "hash_prefix": digest,
                "hash_short": _short(digest),
                "hash_len": len(digest),
                "phash_len": len(str(row.get("phash") or "")),
                "note": str(row.get("note") or ""),
                "source_ref": source_ref,
                "source_label": group_display_name(source_ref, labels, names),
                "source": str(row.get("source") or ""),
                "created_at": float(row.get("created_at") or 0.0),
            })
        return json_ok({
            "list_id": list_id,
            "name": str(definition.get("name") or ""),
            "builtin": bool(definition.get("builtin")),
            "entries": entries,
            "total": int(total),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(entries) < int(total),
        })

    async def export(**kw: Any) -> Any:
        """导出某张表（json / csv）。"""
        store = _store()
        list_id = _as_int(_pick(kw, "list_id", 0), 0)
        fmt = str(_pick(kw, "format", "json") or "json").strip().lower()
        if fmt not in ("json", "csv"):
            return json_err("format 只能是 json 或 csv")
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        try:
            definition = await store.get_image_list(list_id)
            if not definition:
                return json_err("这张表不存在", 404)
            targets = await store.image_list_targets_of(list_id)
            rows: list[dict[str, Any]] = []
            offset = 0
            while True:
                page = await store.list_image_items(
                    list_id, limit=MAX_ITEMS_PAGE, offset=offset
                )
                if not page:
                    break
                rows.extend(page)
                if len(page) < MAX_ITEMS_PAGE:
                    break
                offset += MAX_ITEMS_PAGE
        except Exception as exc:  # noqa: BLE001
            return json_err(f"导出失败：{type(exc).__name__}", 503)

        name = str(definition.get("name") or "图片黑名单")
        if fmt == "csv":
            lines = ["hash,phash,note,source_ref,created_at"]
            for row in rows:
                lines.append(",".join(
                    '"%s"' % str(row.get(key) or "").replace('"', '""')
                    for key in ("hash", "phash", "note", "source_ref", "created_at")
                ))
            content = "\n".join(lines) + "\n"
        else:
            content = json.dumps(
                {
                    "name": name,
                    "builtin": bool(definition.get("builtin")),
                    "global_scope": bool(definition.get("global_scope")),
                    "targets": list(targets),
                    "exported_count": len(rows),
                    "items": [
                        {
                            "hash": str(row.get("hash") or ""),
                            "phash": str(row.get("phash") or ""),
                            "note": str(row.get("note") or ""),
                            "source_ref": str(row.get("source_ref") or ""),
                            "created_at": float(row.get("created_at") or 0.0),
                        }
                        for row in rows
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        return json_ok({
            "filename": "%s.%s" % (_safe_filename(name), fmt),
            "content": content,
            "count": len(rows),
        })

    # -- 写 -----------------------------------------------------------------

    async def save(**kw: Any) -> Any:
        """新建或更新一张表（名字 / 生效范围 / 每表后果）。"""
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        list_id = _as_int(data.get("list_id"), 0)
        name = str(data.get("name") or "").strip()
        fields: dict[str, Any] = {}
        for key in _EDITABLE:
            if key not in data:
                continue
            raw = data.get(key)
            if key in _BOOL_FIELDS:
                fields[key] = _as_bool(raw, False)
            else:
                fields[key] = _as_int(raw, 0)
        #: 阈值必须是**具体数字**（0–128）。**不再有 -1 = 跟随全局**：
        #: 那个"全局"其实是分群策略里的值，而设置页根本看不到它 ⇒ 面板上写的
        #: 和实际生效的对不上（2026-10-22 用户当场质疑，拍板"值一律 16"）。
        #: 这里把负数钳到 0，而不是默默存 -1：存进去也永远匹配不上任何东西。
        if "phash_max_distance" in fields:
            fields["phash_max_distance"] = max(
                0, min(128, _as_int(fields["phash_max_distance"], 16))
            )
        if "severity" in fields:
            fields["severity"] = max(0, min(10, _as_int(fields["severity"], 0)))
        if "mute_seconds" in fields:
            fields["mute_seconds"] = max(0, _as_int(fields["mute_seconds"], 0))

        try:
            if list_id > 0:
                definition = await store.get_image_list(list_id)
                if not definition:
                    return json_err("这张表不存在（可能刚被删掉）", 404)
                if bool(definition.get("builtin")) and name and name != definition.get("name"):
                    #: 内置表的名字是**稳定锚**（「本群默认表」按名字拼出来）。
                    #: 改名会让"群内拉黑"找不到那张表 —— 那就是拉黑了不生效。
                    return json_err("内置表不能改名（它是「群内拉黑」的落点）", 400)
                updates = dict(fields)
                if name:
                    updates["name"] = name
                if not await store.update_image_list(list_id, **updates):
                    return json_err("保存失败（没有这一列或值不合法）", 400)
            else:
                if not name:
                    return json_err("表名不能为空")
                if name.startswith("群内拉黑 · ") or name == "全局拉黑":
                    return json_err("这个名字是内置表保留的，请换一个", 400)
                #: ★ 重名必须**明确拒绝**。早期这里走 `ensure_image_list`
                #: （"同名即复用"）⇒ 用户点「新建」看起来成功、实际把一张
                #: 正在用的表的后果全改了，而且没有任何提示。那是本项目
                #: 最忌讳的一类失效（看起来成功、实际改了别的对象）。
                clash = await store.get_image_list(name=name)
                if clash is not None:
                    try:
                        clash_count = int(
                            await store.count_image_items(int(clash["id"])) or 0
                        )
                    except Exception:  # noqa: BLE001 数不出来也要把话说全
                        clash_count = -1
                    scope_text = (
                        "在所有群生效" if clash.get("global_scope")
                        else "只在指定群生效"
                    )
                    count_text = (
                        "%d 条记录" % clash_count if clash_count >= 0
                        else "条数暂时读不出来"
                    )
                    return json_err(
                        "已经有同名的表「%s」了（%s，%s）。换个名字，"
                        "或者直接在上面那张表上编辑。" % (name, count_text, scope_text),
                        409,
                    )
                global_scope = _as_bool(data.get("global_scope"), False)
                list_id = int(await store.create_image_list(
                    name, global_scope=global_scope, **fields
                ) or 0)
                if list_id <= 0:
                    return json_err("新建失败（表名可能刚被别人占用，或存储未就绪）", 400)
            targets = data.get("targets")
            if isinstance(targets, (list, tuple)):
                cleaned = [str(item).strip() for item in targets if str(item).strip()]
                if not await store.set_image_list_targets(list_id, cleaned):
                    return json_err("保存生效群失败", 503)
        except Exception as exc:  # noqa: BLE001
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        return json_ok({"saved": True, "list_id": list_id, "name": name})

    async def delete(**kw: Any) -> Any:
        """删一张表。**内置表拒删**（删了命令就没落点了）。"""
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        list_id = _as_int(data.get("list_id"), 0)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        try:
            definition = await store.get_image_list(list_id)
            if not definition:
                return json_err("这张表不存在（可能已经删过了）", 404)
            #: 与存储层**同一个判据**（`delete_block_reason`）—— 面板这边先拒，
            #: 是为了给出一句能指导下一步的话；真正执行时存储层还会再判一次。
            blocked = delete_block_reason(definition)
            if blocked:
                return json_err(blocked, 400)
            if not await store.delete_image_list(list_id):
                return json_err("删除失败", 503)
        except Exception as exc:  # noqa: BLE001
            return json_err(f"删除失败：{type(exc).__name__}", 503)
        return json_ok({"deleted": True})

    async def item_remove(**kw: Any) -> Any:
        """在某张表里按前缀删条目。"""
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        list_id = _as_int(data.get("list_id"), 0)
        digest = normalize_hash(data.get("hash_prefix") or data.get("hash_short"))
        if list_id <= 0:
            return json_err("list_id 不能为空")
        if len(digest) < 8:
            return json_err("hash_prefix 至少 8 位十六进制", 400)
        try:
            removed = int(await store.remove_image_items_by_prefix(list_id, digest) or 0)
        except Exception as exc:  # noqa: BLE001
            return json_err(f"移除失败：{type(exc).__name__}", 503)
        return json_ok({"removed": removed})

    async def import_preview(**kw: Any) -> Any:
        """**预演**：算出每张图的哈希、判重复 / 超限，不写库。"""
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        raw_items = data.get("images")
        if not isinstance(raw_items, (list, tuple)) or not raw_items:
            return json_err("images 不能为空（一次至少一张图）")
        if len(raw_items) > MAX_IMPORT_FILES:
            batches = (len(raw_items) + MAX_IMPORT_FILES - 1) // MAX_IMPORT_FILES
            return json_err(
                "一次最多 %d 张图，你给了 %d 张 —— 请分成 %d 批提交"
                % (MAX_IMPORT_FILES, len(raw_items), batches),
                413,
            )
        try:
            definition = await store.get_image_list(list_id)
            if not definition:
                return json_err("这张表不存在", 404)
            capacity = _max_items()
            total_now = int(await store.count_image_items(list_id))
        except Exception as exc:  # noqa: BLE001
            return json_err(f"预演失败：{type(exc).__name__}", 503)
        cap = capacity if capacity > 0 else 20_000
        existing = await _existing_hashes(store, list_id, cap)

        rows: list[dict[str, Any]] = []
        counts = {"new": 0, "duplicate": 0, "invalid": 0, "full": 0}
        seen_in_batch: set[str] = set()
        room = max(0, capacity - total_now) if capacity > 0 else 10_000
        for index, entry in enumerate(raw_items):
            name = ""
            payload: Any = entry
            if isinstance(entry, Mapping):
                payload = entry.get("image")
                name = str(entry.get("name") or "")
            row: dict[str, Any] = {"index": index, "name": name}
            text = _extract_payload(payload)
            if text is None:
                row.update({"status": "invalid", "message": "不是合法的 base64"})
                counts["invalid"] += 1
                rows.append(row)
                continue
            if len(text) > MAX_UPLOAD_B64_CHARS:
                row.update({"status": "invalid",
                            "message": "太大（上限 %d MB）" % MAX_UPLOAD_MB})
                counts["invalid"] += 1
                rows.append(row)
                continue
            raw = _decode_b64(_strip_b64_whitespace(text))
            if raw is None or len(raw) > MAX_UPLOAD_BYTES:
                row.update({"status": "invalid", "message": "解码失败或超出体积上限"})
                counts["invalid"] += 1
                rows.append(row)
                continue
            digest = hashlib.sha256(raw).hexdigest()
            probe, note = _phash_of(raw)
            row.update({
                "hash": digest,
                "hash_prefix": digest,
                "hash_short": _short(digest),
                "phash": probe,
                "phash_note": note,
                "bytes": len(raw),
            })
            if digest in existing or digest in seen_in_batch:
                row.update({"status": "duplicate", "message": "表里已经有这张图"})
                counts["duplicate"] += 1
            elif room <= 0:
                row.update({"status": "full",
                            "message": "这张表已满，需要先清理或调大「单表条目上限」"})
                counts["full"] += 1
            else:
                row.update({"status": "new", "message": ""})
                counts["new"] += 1
                room -= 1
            seen_in_batch.add(digest)
            rows.append(row)

        return json_ok({
            "list_id": list_id,
            "list_name": str(definition.get("name") or ""),
            "items": rows,
            "summary": {
                "total": len(rows),
                "new": counts["new"],
                "duplicate": counts["duplicate"],
                "invalid": counts["invalid"],
                "full": counts["full"],
                #: 预演与实际落库**必须是同一批哈希**：前端把这个数量原样提交。
                "max_items": capacity,
                "existing": len(existing),
            },
        })

    async def import_apply(**kw: Any) -> Any:
        """**落库**：按预演给出的哈希写进去（不再看文件本体）。"""
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        if store is None or not bool(getattr(store, "ready", False)):
            return json_err("存储未就绪", 503)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        raw_items = data.get("items")
        if not isinstance(raw_items, (list, tuple)) or not raw_items:
            return json_err("items 不能为空（请先预演）")
        if len(raw_items) > MAX_IMPORT_FILES:
            return json_err("一次最多落库 %d 条，请分批" % MAX_IMPORT_FILES, 413)
        note = str(data.get("note") or "批量导入").strip()[:MAX_NOTE_CHARS]
        capacity = _max_items()
        added = duplicate = invalid = failed = 0
        reasons: dict[str, int] = {}
        list_name = ""
        try:
            definition = await store.get_image_list(list_id)
            if not definition:
                return json_err("这张表不存在", 404)
            list_name = str(definition.get("name") or "")
        except Exception as exc:  # noqa: BLE001
            return json_err(f"落库失败：{type(exc).__name__}", 503)

        for entry in raw_items:
            if not isinstance(entry, Mapping):
                invalid += 1
                continue
            digest = str(entry.get("hash") or entry.get("hash_prefix") or "")
            probe = str(entry.get("phash") or "")
            ok, reason = await store.add_image_item(
                list_id, digest, phash=probe, note=note,
                source="import", source_ref="", max_items=capacity,
            )
            if ok:
                added += 1
                continue
            reasons[reason] = reasons.get(reason, 0) + 1
            if reason == "duplicate":
                duplicate += 1
            elif reason == "bad_hash":
                invalid += 1
            else:
                failed += 1
        #: 判定依据变了 ⇒ 清复读缓存（否则旧 PASS 记录会盖在新结论上）。
        try:
            from features.cache_feature import drop_dedup_cache

            drop_dedup_cache(services, "")
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 导入后清缓存失败：%s", type(exc).__name__)
        return json_ok({
            "list_id": list_id,
            "list_name": list_name,
            "added": added,
            "duplicate": duplicate,
            "invalid": invalid,
            "failed": failed,
            "reasons": reasons,
        })

    return {
        "imagelists/list": lists,
        "imagelists/items": items,
        "imagelists/export": export,
        "imagelists/save": save,
        "imagelists/delete": delete,
        "imagelists/item_remove": item_remove,
        "imagelists/import_preview": import_preview,
        "imagelists/import_apply": import_apply,
    }


__all__ = ["MAX_IMPORT_FILES", "build_imagelist_handlers"]
