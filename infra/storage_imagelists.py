"""图片黑名单的**分表**持久化 —— ``image_list_defs`` / ``image_list_targets`` / ``image_list_items``。

为什么要从"单表 + scope"改成三表（v0.68.0，用户要求）
-----------------------------------------------------
原来的模型是 ``image_blacklist(hash, scope)``：一条图要么全局、要么属于某一个群。
用户要的是**像文字词表那样**：可以建多张表、每张表有自己的后果、可以让一张表在多个群生效。
⇒ 语义从"一条图属于一个范围"变成"一张表被哪些群用"，单表模型装不下。

三表的分工与 ``infra/storage_wordlists.py`` 对应（**刻意同名同义**，前端/后端能共用渲染逻辑）：

* ``image_list_defs``    —— 表定义（名字 / 生效范围 / 后果 / pHash 阈值）；
* ``image_list_targets`` —— 生效群（``global_scope=0`` 时用；=1 表示"所有群"）；
* ``image_list_items``   —— 条目（sha256 + 感知指纹）。

★ 图片侧**没有**"简繁转换 / 文字归一化"这种东西 —— 图片只有两个可配项，
且都在**表**上（v0.68.0 收归，2026-10-22 用户拍板）：

* ``phash_enable``       —— 这张表比不比感知哈希；
* ``phash_max_distance`` —— 允许差多少位仍算同一张（**具体数字**）。

⚠️ 这里**没有** ``-1 = 跟随全局``。旧实现有，但那个"全局"其实来自
``group_policies`` 的分群配置（设置页根本看不到它），于是面板上写的
"跟随全局"和实际生效值对不上 —— 用户当场质疑「那这里跟的是哪个值呢」。
现在**看到什么就是什么**；老库里的 ``-1`` 由 :func:`migrate_image_lists_v2`
统一落成 ``16``。

每群一张「群内拉黑」表（用户指定的语义）
----------------------------------------
群内命令拉黑**只写本群那张默认表**；``ensure_group_list()`` 负责**懒创建**
（某个群第一次拉黑时才建，不给所有群预建空表）。全局拉黑**只能从控制台**做
（``features/image_command_feature.py`` 里已经拒绝群内的「全局」参数）。

只在临时库上跑过，不碰生产数据。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from typing import Any, Iterable, Mapping

from core.log import get_logger
from infra.imagecache import DEFAULT_MIN_PREFIX

_log = get_logger()

#: 内置表名。**前缀是稳定锚**（前端靠它判断"这是群表"、面板靠它拒绝占用）：
#: 群表名 = ``群内拉黑 · <群备注>（<群标识后 N 位>）``，见 :func:`group_list_name`。
GLOBAL_LIST_NAME = "全局拉黑"
GROUP_LIST_PREFIX = "群内拉黑 · "

#: 群表名里群标识保留几位。user 2026-10-22：「一长串群 ID 并不太方便看，
#: 建议除了群 ID 之外，还加上群备注」。完整 openid 30+ 字符 ⇒ 取尾部 6 位，
#: 与备注一起构成"能认出来 + 能唯一定位"的名字。真撞名会按阶梯加长。
GROUP_ID_SUFFIX = 6

#: 备注在表名里最多留几个字（超了截断加省略号）。太长会把面板表格撑破。
GROUP_LABEL_MAX = 24

#: 撞名时逐步加长的阶梯（最后一级是完整群标识）。
#: 为什么要有它：备注可能重名（两个群都叫"测试群"），尾部 6 位理论上也可能撞。
#: **不许静默失败**：一路加长到底仍撞 ⇒ 不建表 + 打 ERROR（见 `_img_ensure_group_list`）。
_ID_LEN_LADDER: tuple[int, ...] = (6, 8, 12, 16, 24, 32, 64)


def _clean_label(label: Any) -> str:
    """把群备注收拾成能进表名的文本。

    * 换行/连续空白压成单个空格（表名会出现在一行表格里）；
    * 去掉 ``<`` ``>`` —— 面板的「生效范围」是 ``innerHTML`` 注入的共享栅格，
      带尖括号会被当标签解析掉（本项目前端铁律）；
    * 超长截断并加 ``…``（**截断要有可见信号**，不许悄悄砍掉）。
    """
    text = " ".join(str(label or "").replace("\r", " ").replace("\n", " ").split())
    text = "".join(ch for ch in text if ch.isprintable() and ch not in "<>")
    if len(text) > GROUP_LABEL_MAX:
        text = text[: GROUP_LABEL_MAX - 1] + "…"
    return text


def group_list_name(
    group_ref: str, label: str = "", *, id_len: int = GROUP_ID_SUFFIX
) -> str:
    """群默认表的**展示名**。``群内拉黑 · <备注>（<群标识后N位>）``。

    ★ 名字**只是展示文本，不是身份**：查找一律按 ``group_owner``（见
    :meth:`ImageListMixin.find_group_list`）。这正是"备注能改、名字能跟着改"
    的前提 —— 早期实现拿名字当查找键，备注一变就会给同一个群建出第二张表。
    """
    token = str(group_ref or "").strip()
    if not token:
        return GROUP_LIST_PREFIX.rstrip()
    tail = token[-id_len:] if id_len < len(token) else token
    clean = _clean_label(label)
    if clean:
        return "%s%s（%s）" % (GROUP_LIST_PREFIX, clean, tail)
    return GROUP_LIST_PREFIX + tail


def _label_for_owner(conn: Any, group_ref: str) -> str:
    """该群**用户自己填的备注**（``group_bindings.label``），没有则空串。

    ★ 口径必须与面板一致（``features/webui_view_common.group_name_maps``）：
    备注 = 绑定记录里的 ``label``（在控制台「群与绑定」页建绑定时填的那个）。
    **刻意不用平台群名**（``group_meta.name``）—— 群名会被群主
    改，改了表名跟着变就成了"我明明没动，名字自己变了"，反而更难认。
    """
    token = str(group_ref or "").strip()
    if not token:
        return ""
    try:
        #: 延迟导入：`storage_pairings` 会 import 本包的其它 storage 模块，
        #: 模块级导入有可能成环（同 `list_id_for_scope` 里那处延迟导入的理由）。
        from infra.storage_pairings import STATUS_BOUND
    except Exception:  # noqa: BLE001
        STATUS_BOUND = "bound"
    try:
        row = conn.execute(
            "SELECT label FROM group_bindings WHERE group_ref = ? AND status = ?"
            " ORDER BY bound_at DESC, created_at DESC LIMIT 1",
            (token, STATUS_BOUND),
        ).fetchone()
    except Exception:  # noqa: BLE001 老库/异常结构：没有备注就是没有，不阻断建表
        return ""
    return str(row[0] or "").strip() if row else ""


def delete_block_reason(definition: Mapping[str, Any] | None) -> str:
    """这张表能不能删：能删返回空串，不能删返回**给人看的原因**。

    ★ **唯一判据** —— 存储层（真正执行删除）与面板路由（决定按钮亮不亮、
    给出什么提示）都调它。两处各写一遍必然漂移，表现就是"按钮是亮的、
    后端却拒"或者反过来（本项目最忌讳的那类静默不一致）。

    规则（用户 2026-10-22 拍板）：
    * 「全局拉黑」**不许删** —— 它是控制台全局上传的落点，删了就没地方写；
    * 「群内拉黑 · 群」**可以删** —— 语义就是"清掉这个群的黑名单"；
      删完这张表就不存在，下次这个群再发命令时 `ensure_group_list()`
      会**重新建一张空表**（懒创建），所以不会"以后找不到表"；
    * 用户自建表本来就可删。
    """
    if not isinstance(definition, Mapping):
        return "这张表不存在（可能已经删过了）"
    name = str(definition.get("name") or "")
    if name == GLOBAL_LIST_NAME:
        return ("「全局拉黑」不能删除：控制台的全局上传要写进这张表。"
                "如果只是想让它暂时失效，把「启用这张表」关掉即可。")
    return ""


#: 条目哈希的字符集：sha256 十六进制。**不猜**别的形态。
_HEX_RE = re.compile(r"^[0-9a-f]{16,64}$")

#: 相似图片匹配每批读取的感知指纹数量（后续批次继续扫描，不截断总量）。
MAX_MATCH_ROWS = 20000

#: ``defs`` 表里允许被"表设置"修改的列（白名单，不接受任意列名拼 SQL）。
#: 感知哈希阈值的**内置默认值**（每张表自己存一个具体数字，这里是"新表建出来
#: 是多少"以及"读到脏值回落成多少"的唯一出处）。
#:
#: 数值 16 来自实测校准：现实转码最坏差 10 位、极端转码最坏 20 位，而"不同图"的距离
#: 地板是 106 位 ⇒ 16 既覆盖全部现实转码，离误判地板还有 90 位余量。
#: ⚠️ ``infra/storage.py`` 的建表语句里也有一个 ``DEFAULT 16``（SQL 字面量，
#: 无法引用 Python 常量）—— 两处必须一致，``tests/test_image_list_phash_migration.py``
#: 用"真造全新库再读回默认值"的方式钉住它们。
DEFAULT_PHASH_DISTANCE = 16

#: ``defs`` 表里允许被"表设置"修改的列（白名单，不接受任意列名拼 SQL）。
_UPDATABLE = frozenset({
    "name", "enabled", "recall", "notify", "warn", "mute",
    "mute_seconds", "severity", "global_scope",
    "phash_max_distance", "phash_enable",
})

#: 读定义表的**显式列清单** —— 与 :func:`_row_to_def` 的元组解包必须逐位对齐。
#: ``phash_enable`` 放**末尾**：老库靠 ``ALTER TABLE ADD COLUMN`` 追加它，
#: 只有放末尾才能让全新库与升级库读到同一个顺序（错位会静默串值）。
#:
#: ★ 写成元组再 ``join``（而不是一整条字符串）：解包长度可以直接拿
#: ``len(_DEF_COLS_LIST)`` 比，**不需要在第二处再写一个魔法数字** ——
#: 本项目踩过"两处各写 17，谁都以为对方对"的亏。
_DEF_COLS_LIST: tuple[str, ...] = (
    "id", "name", "enabled", "recall", "notify", "warn", "mute",
    "mute_seconds", "severity", "global_scope", "builtin",
    "group_owner", "phash_max_distance", "created_at", "updated_at",
    "phash_enable",
)
_DEF_COLS = ", ".join(_DEF_COLS_LIST)


def _as_bool(value: Any, default: bool = False) -> int:
    if value is None:
        return 1 if default else 0
    return 1 if bool(value) else 0


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_to_def(row: Iterable[Any]) -> dict[str, Any]:
    values = tuple(row)
    if len(values) != len(_DEF_COLS_LIST):
        #: ★ 显式报错而不是让元组解包抛一个看不懂的 ``ValueError``：
        #: 列清单与解包一旦不同步，**所有**读路径都会失败 → 上层 catch 成
        #: "空清单" → 图片黑名单整体静默失效。这条消息要能被搜到、能指路。
        raise ValueError(
            "image_list_defs 列数与解包不一致：读到 %d 列，期望 %d 列"
            "（`_DEF_COLS_LIST` 与 `_row_to_def` 必须同步）"
            % (len(values), len(_DEF_COLS_LIST))
        )
    (lid, name, enabled, recall, notify, warn, mute, mute_seconds,
     severity, global_scope, builtin, group_owner,
     phash_max_distance, created_at, updated_at, phash_enable) = values
    return {
        "id": int(lid),
        "name": str(name or ""),
        "enabled": bool(enabled),
        "recall": bool(recall),
        "notify": bool(notify),
        "warn": bool(warn),
        "mute": bool(mute),
        "mute_seconds": int(mute_seconds or 0),
        "severity": int(severity or 0),
        "global_scope": bool(global_scope),
        "builtin": bool(builtin),
        "group_owner": str(group_owner or ""),
        #: 老库/坏数据里可能是 NULL 或负数 ⇒ 一律回落到常量默认值，
        #: 不再有 "-1 = 跟随"（那个语义已经取消，见模块头）。
        "phash_max_distance": int(
            DEFAULT_PHASH_DISTANCE
            if phash_max_distance is None or int(phash_max_distance) < 0
            else phash_max_distance
        ),
        "phash_enable": bool(phash_enable) if phash_enable is not None else True,
        "created_at": float(created_at or 0.0),
        "updated_at": float(updated_at or 0.0),
    }


class ImageListMixin:
    """三张图片黑名单表的读写。宿主 ``SqliteStore`` 提供 ``_conn`` / ``_lock`` / ``ready``。"""

    #: ⚠️ **私有方法一律带 `_img_` 前缀**：`SqliteStore` 是**多继承拼出来的**，
    #: 同名方法会被 MRO 里靠前的那个**静默覆盖**（本项目叫「后定义者赢」）。
    #: v0.68.0 实测踩到：`_set_targets` / `_delete_def` 与 `WordListDefMixin` 撞名，
    #: 于是**词表的** `set_targets()` 实际跑的是图片那套 SQL，两条词表测试当场红。
    #: ⇒ 新增私有方法时先 grep 一遍 `infra/storage_*.py` 有没有同名。

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def image_lists_migrated(self) -> bool:
        """旧 ``image_blacklist`` 是否**已经搬进**新三表（只读 ``kv`` 标记）。

        为什么要它：服务层据此决定"走新表"还是"回退旧表"。
        **不能**用"新表查不到就试试旧表"——旧表在迁移后是原样保留的（为了能回退），
        每次都查它会让"在新表里解除拉黑"变成**解除不掉**（旧表那条仍然命中）。
        """
        if not self.ready:
            return False
        try:
            return bool(await asyncio.to_thread(self._img_migrated_flag))
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "[N-Guard] 读取图片黑名单迁移标记失败：%s", type(exc).__name__
            )
            #: 读不到标记 ⇒ 按"没迁移"处理（宁可用旧表继续拦，也不静默放开）。
            return False

    def _img_migrated_flag(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM kv WHERE key = ?", (KV_IMAGE_LISTS_V1,)
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # 表定义
    # ------------------------------------------------------------------

    async def list_image_lists(self) -> list[dict[str, Any]]:
        """所有表定义（含停用的）。读失败返回空列表并留痕 —— 不抛给领域层。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._list_defs)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取图片黑名单表失败：%s", type(exc).__name__)
            return []

    def _list_defs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_DEF_COLS} FROM image_list_defs ORDER BY builtin DESC, id"
            ).fetchall()
        return [_row_to_def(r) for r in rows]

    async def get_image_list(
        self, list_id: Any = None, *, name: str = ""
    ) -> dict[str, Any] | None:
        """按 id 或名字取一张表。两个都没给 / 都没有 ⇒ ``None``。"""
        if not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._get_def, list_id, name)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取图片黑名单表失败：%s", type(exc).__name__)
            return None

    def _get_def(self, list_id: Any, name: str) -> dict[str, Any] | None:
        with self._lock:
            if list_id is not None:
                row = self._conn.execute(
                    f"SELECT {_DEF_COLS} FROM image_list_defs WHERE id = ?",
                    (_as_int(list_id),),
                ).fetchone()
            elif name:
                row = self._conn.execute(
                    f"SELECT {_DEF_COLS} FROM image_list_defs WHERE name = ?", (name,)
                ).fetchone()
            else:
                row = None
        return _row_to_def(row) if row else None

    async def find_group_list(self, group_ref: str) -> dict[str, Any] | None:
        """按 **``group_owner``** 找某群的默认表（**不是按名字**）。

        ★ 为什么不能按名字找：群表名里带**群备注**，而备注是用户可改的文本
        （而且以后会开放编辑）⇒ 名字一变，"按名字找"就找不到了，下一句命令
        就会**再建一张**新表，两张表各拦一半 —— 表现是"拉黑了但只拦一部分"，
        而且两条记录都在库里、查不出错。所以身份只能是 ``(builtin, group_owner)``，
        名字纯粹是展示文本。
        """
        if not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._img_find_group_list, str(group_ref or ""))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 查找群内图片黑名单表失败：%s", type(exc).__name__)
            return None

    def _img_find_group_list(self, group_ref: str) -> dict[str, Any] | None:
        token = str(group_ref or "").strip()
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_DEF_COLS} FROM image_list_defs"
                " WHERE builtin = 1 AND group_owner = ? ORDER BY id LIMIT 1",
                (token,),
            ).fetchone()
        return _row_to_def(row) if row else None

    async def create_image_list(
        self,
        name: str,
        *,
        global_scope: bool = True,
        group_owner: str = "",
        **fields: Any,
    ) -> int:
        """**严格**新建一张用户自建表：同名一律失败（返回 0，**绝不静默复用**）。

        为什么不能复用 :meth:`ensure_image_list`：那个是"同名就返回已有 id"，
        用在面板「新建」上就变成 **"新建"其实改的是别人的表** —— 用户以为
        建了一张空表，实际把一张正在用的表的后果全改了，而且没有任何提示。
        本项目把这类"看起来成功、实际改了别的对象"列为最危险的一类。
        """
        clean = str(name or "").strip()
        if not self.ready or not clean:
            return 0
        existing = await self.get_image_list(name=clean)
        if existing is not None:
            _log.info(
                "[N-Guard] 拒绝新建图片黑名单表：名字已被占用（id=%d）",
                int(existing.get("id") or 0),
            )
            return 0
        try:
            return await asyncio.to_thread(
                self._insert_def, clean, global_scope, False, group_owner, fields
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 新建图片黑名单表失败：%s", type(exc).__name__)
            return 0

    async def ensure_image_list(
        self,
        name: str,
        *,
        global_scope: bool = True,
        builtin: bool = False,
        group_owner: str = "",
        **fields: Any,
    ) -> int:
        """确保某张表存在，返回它的 id（0 = 没建成）。

        **并发安全**：``name`` 有 UNIQUE 约束，两条命令同时建表时后一条会撞约束 ——
        这里 ``INSERT OR IGNORE`` 之后**再查一次**，于是两条路径都拿到同一个 id
        （不靠"谁先谁后"猜）。

        ⚠️ **"同名即复用"只对内置表成立**（``ensure_global_list`` 用它来保证
        「全局拉黑」有且只有一张）。用户自建表的新建入口是
        :meth:`create_image_list`（严格，同名报错）。
        """
        if not self.ready or not str(name or "").strip():
            return 0
        clean = str(name).strip()
        existing = await self.get_image_list(name=clean)
        if existing is not None:
            return int(existing["id"])
        try:
            return await asyncio.to_thread(
                self._insert_def, clean, global_scope, builtin, group_owner, fields
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 建图片黑名单表失败：%s", type(exc).__name__)
            return 0

    def _insert_def(
        self, name: str, global_scope: bool, builtin: bool,
        group_owner: str, fields: Mapping[str, Any],
    ) -> int:
        now = time.time()
        cols = ["name", "enabled", "recall", "notify", "warn", "mute",
                "mute_seconds", "severity", "global_scope",
                "builtin", "group_owner", "phash_max_distance",
                "created_at", "updated_at", "phash_enable"]
        values: dict[str, Any] = {
            "name": name,
            "enabled": 1,
            #: 新表默认**只撤回**：与老行为（命中图片黑名单就撤回）一致，
            #: 其余后果（警告/通知/禁言）默认关 —— 不替用户预设更严的动作。
            "recall": 1, "notify": 0, "warn": 0, "mute": 0,
            "mute_seconds": 600, "severity": 10,
            "global_scope": _as_bool(global_scope, True),
            "builtin": _as_bool(builtin, False),
            "group_owner": str(group_owner or ""),
            #: 新表的阈值是**具体数字**（不再有 -1 = 跟随）。
            "phash_max_distance": DEFAULT_PHASH_DISTANCE,
            #: 新表默认**参与**感知哈希：关掉它等于回到"只有精确哈希"，
            #: 而那个行为在 2026-10-04 真机事故里是根因（平台重编码后永远对不上）。
            "phash_enable": 1,
            "created_at": now, "updated_at": now,
        }
        for key, value in (fields or {}).items():
            if key in _UPDATABLE:
                values[key] = value
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO image_list_defs"
                f" ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                tuple(values[c] for c in cols),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM image_list_defs WHERE name = ?", (name,)
            ).fetchone()
        return int(row[0]) if row else 0

    async def update_image_list(self, list_id: Any, **fields: Any) -> bool:
        """改表设置。只接受 :data:`_UPDATABLE` 里的列（白名单，不拼任意列名）。"""
        if not self.ready:
            return False
        pairs = {k: v for k, v in (fields or {}).items() if k in _UPDATABLE}
        if not pairs:
            return False
        try:
            return await asyncio.to_thread(self._update_def, _as_int(list_id), pairs)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 更新图片黑名单表失败：%s", type(exc).__name__)
            return False

    def _update_def(self, list_id: int, pairs: Mapping[str, Any]) -> bool:
        if list_id <= 0:
            return False
        cols = ", ".join(f"{k} = ?" for k in pairs)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE image_list_defs SET {cols}, updated_at = ? WHERE id = ?",
                (*pairs.values(), time.time(), list_id),
            )
            self._conn.commit()
            return bool(cur.rowcount)

    async def delete_image_list(self, list_id: Any) -> bool:
        """删表（连同生效群与条目）。

        「全局拉黑」不许删；「群内拉黑 · 群」**可以删**（= 清掉这个群的黑名单）。
        判据见 :func:`delete_block_reason`。
        """
        if not self.ready:
            return False
        try:
            return await asyncio.to_thread(self._img_delete_def, _as_int(list_id))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 删除图片黑名单表失败：%s", type(exc).__name__)
            return False

    def _img_delete_def(self, list_id: int) -> bool:
        if list_id <= 0:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT name, builtin FROM image_list_defs WHERE id = ?", (list_id,)
            ).fetchone()
            if not row:
                return False
            reason = delete_block_reason({"name": row[0], "builtin": bool(row[1])})
            if reason:
                _log.warning(
                    "[N-Guard] 拒绝删除图片黑名单表（id=%d）：%s", list_id, reason
                )
                return False
            self._conn.execute("DELETE FROM image_list_items WHERE list_id = ?", (list_id,))
            self._conn.execute("DELETE FROM image_list_targets WHERE list_id = ?", (list_id,))
            cur = self._conn.execute("DELETE FROM image_list_defs WHERE id = ?", (list_id,))
            self._conn.commit()
            return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # 生效群
    # ------------------------------------------------------------------

    async def image_list_targets_of(self, list_id: Any) -> list[str]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._targets_of, _as_int(list_id))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取图片表生效群失败：%s", type(exc).__name__)
            return []

    def _targets_of(self, list_id: int) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref FROM image_list_targets WHERE list_id = ? ORDER BY group_ref",
                (list_id,),
            ).fetchall()
        return [str(r[0]) for r in rows if r and r[0]]

    async def set_image_list_targets(self, list_id: Any, groups: Iterable[str]) -> bool:
        """整组替换生效群（先删后插，单事务）。返回是否成功。"""
        if not self.ready:
            return False
        clean: list[str] = []
        for g in groups or ():
            token = str(g or "").strip()
            if token and token not in clean:
                clean.append(token)
        try:
            await asyncio.to_thread(self._img_set_targets, _as_int(list_id), clean)
            return True
        except Exception as exc:  # noqa: BLE001
            _log.warning("[-N-Guard] 写图片表生效群失败：%s", type(exc).__name__)
            return False

    def _img_set_targets(self, list_id: int, groups: list[str]) -> None:
        if list_id <= 0:
            return
        with self._lock:
            self._conn.execute(
                "DELETE FROM image_list_targets WHERE list_id = ?", (list_id,)
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO image_list_targets (list_id, group_ref) VALUES (?,?)",
                [(list_id, g) for g in groups],
            )
            self._conn.commit()

    def _ensure_target(self, list_id: int, group_ref: str) -> None:
        """补一行生效群（幂等）。**不删除**已有行。"""
        with self._lock:
            self._img_ensure_target_locked(list_id, group_ref)

    def _img_ensure_target_locked(self, list_id: int, group_ref: str) -> None:
        """同上，但**调用方必须已持有 ``self._lock``**（`threading.Lock` 不可重入）。"""
        if list_id <= 0 or not group_ref:
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO image_list_targets (list_id, group_ref) VALUES (?,?)",
            (list_id, group_ref),
        )
        self._conn.commit()

    async def image_lists_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        """本群**此刻生效**的表：``enabled=1`` 且（``global_scope=1`` 或 targets 命中）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._lists_for_group, str(group_ref or ""))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取本群图片黑名单表失败：%s", type(exc).__name__)
            return []

    def _lists_for_group_locked(self, group_ref: str) -> list[dict[str, Any]]:
        """**调用方必须已经持有 ``self._lock``。**

        ⚠️ 为什么单独拆一支：`_lock` 是 ``threading.Lock``（**不可重入**）。
        `_match()` 需要在同一个临界区里先取表定义、再取条目 —— 它若直接调
        加锁版本的 `_lists_for_group()`，就会**自己等自己**，进程直接卡死
        （v0.68.0 冒烟时实测：卡在这一步 2 分 53 秒、一个字都不输出）。
        """
        rows = self._conn.execute(
            f"SELECT {_DEF_COLS} FROM image_list_defs WHERE enabled = 1"
            " AND (global_scope = 1 OR id IN"
            "      (SELECT list_id FROM image_list_targets WHERE group_ref = ?))"
            " ORDER BY builtin DESC, id",
            (group_ref,),
        ).fetchall()
        return [_row_to_def(r) for r in rows]

    def _lists_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._lists_for_group_locked(group_ref)

    async def has_phash_for_group(self, group_ref: str) -> bool:
        """本群**此刻生效**的表里，是否存在**带感知指纹**的条目。

        为什么必须有它（2026-10-22 真机缺陷）：入站图片要不要算感知指纹，是由
        「库里有没有指纹可比」决定的（算一次 ~7ms，不能每条消息白跑）。
        这个判据原先读的是**旧单表** `image_blacklist`，而群内命令早已写进**新三表**
        ⇒ 永远判成"没有指纹" ⇒ **入站图片根本不计算指纹** ⇒ 感知轨永远没有输入。
        用户看到的就是：「同一张图，勾原图发能拦，不勾（重新压缩过）就检测不到」。

        ★ 判据必须与 :meth:`match_image_lists` **同源**：匹配读哪张表，这里就读哪张表。
        """
        if not self.ready:
            return False
        try:
            return bool(
                await asyncio.to_thread(self._img_has_phash_for_group, str(group_ref or ""))
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 查询图片指纹是否存在失败：%s", type(exc).__name__)
            #: 读不到就**抛给调用方**，由它决定"多算" —— 在这里吞成 False
            #: 等于把感知轨整条关掉，那是静默失效。
            raise

    def _img_has_phash_for_group(self, group_ref: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM image_list_items i"
                " JOIN image_list_defs d ON d.id = i.list_id"
                " WHERE d.enabled = 1 AND d.phash_enable = 1 AND i.phash <> ''"
                "   AND (d.global_scope = 1 OR d.id IN"
                "        (SELECT list_id FROM image_list_targets WHERE group_ref = ?))"
                " LIMIT 1",
                (group_ref,),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # 每群 / 全局默认表（懒创建）
    # ------------------------------------------------------------------

    async def ensure_group_list(self, group_ref: str) -> int:
        """确保本群那张「群内拉黑 · <群备注>（<群标识后N位>）」存在，返回 id。

        ``0`` = 没建成（**调用方必须把它当成失败**，不能当成"表在但我查不到"）。

        懒创建：没有拉黑过的群不会有一张空表。

        ★ 幂等**按 ``group_owner`` 判，不按名字**。名字里带群备注，而备注是
        可改文本 ⇒ 拿名字当键会给同一个群建出第二张表（两张各拦一半，
        库里两条记录都在、事后谁都查不出错）。
        ★ 名字撞了（两个群备注相同且 ID 尾巴也撞、或有人手工建了同名表）
          按阶梯**加长群标识**重试；一路加长到底仍撞 ⇒ **不建表 + ERROR**。
          绝不退化成"复用同名那张" —— 那会把群内命令写进别人的表。
        """
        token = str(group_ref or "").strip()
        if not token:
            return 0
        try:
            return await asyncio.to_thread(self._img_ensure_group_list, token)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 创建群内图片黑名单表失败：%s", type(exc).__name__)
            return 0

    def _img_ensure_group_list(self, token: str) -> int:
        with self._lock:
            label = _label_for_owner(self._conn, token)
            row = self._conn.execute(
                "SELECT id, name FROM image_list_defs"
                " WHERE builtin = 1 AND group_owner = ? ORDER BY id LIMIT 1",
                (token,),
            ).fetchone()
            if row:
                list_id = int(row[0])
                #: 备注改过 / 老格式（完整 openid）⇒ 把名字同步成当前规则。
                self._img_sync_group_name_locked(list_id, token, label, str(row[1] or ""))
            else:
                list_id = self._img_insert_group_def_locked(token, label)
            if list_id:
                #: ⚠️ 必须有这一步：只建 defs、不写 targets 的话，这张群表
                #: **不在任何群生效**（`image_lists_for_group` 查不到它）——
                #: 表现就是「群内拉黑写进去了、但从来不拦」。冒烟实测踩到过。
                #: 用 INSERT OR IGNORE（不是整组替换）：用户可能后来把这张表
                #: 手工扩到多个群，不能被每次调命令重置回单群。
                self._img_ensure_target_locked(list_id, token)
            return list_id

    def _img_sync_group_name_locked(
        self, list_id: int, token: str, label: str, current: str
    ) -> None:
        """把群表名同步成当前规则（**只在真的不同时才写**，幂等）。

        撞名时**保留原名**并打 warning：宁可名字旧一点，也不能因为改名失败
        把整条建表流程搞挂（表还在、还生效，只是叫旧名字）。
        """
        for id_len in _ID_LEN_LADDER:
            wanted = group_list_name(token, label, id_len=id_len)
            if wanted == current:
                return
            taken = self._conn.execute(
                "SELECT id FROM image_list_defs WHERE name = ? AND id <> ?",
                (wanted, list_id),
            ).fetchone()
            if taken is not None:
                continue
            try:
                self._conn.execute(
                    "UPDATE image_list_defs SET name = ?, updated_at = ? WHERE id = ?",
                    (wanted, time.time(), list_id),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                self._conn.rollback()
                continue
            return
        _log.warning(
            "[N-Guard] 群内图片黑名单表改名失败（候选名全被占用），保留原名：%s", current
        )

    def _img_insert_group_def_locked(self, token: str, label: str) -> int:
        """建一张群默认表。撞名就加长群标识重试；全撞返回 0（**不静默复用**）。"""
        now = time.time()
        for id_len in _ID_LEN_LADDER:
            name = group_list_name(token, label, id_len=id_len)
            try:
                cur = self._conn.execute(
                    "INSERT INTO image_list_defs"
                    " (name, enabled, recall, notify, warn, mute,"
                    "  mute_seconds, severity, global_scope, builtin,"
                    "  group_owner, phash_max_distance, created_at, updated_at,"
                    "  phash_enable)"
                    " VALUES (?,1,1,0,0,0,600,10,0,1,?,?,?,?,1)",
                    (name, token, DEFAULT_PHASH_DISTANCE, now, now),
                )
                self._conn.commit()
                return int(cur.lastrowid or 0)
            except sqlite3.IntegrityError:
                self._conn.rollback()
                #: 并发下另一个线程/进程可能刚建好同一群的表（唯一索引在
                #: `group_owner` 上）⇒ 先按 owner 回查，命中就直接用它。
                winner = self._conn.execute(
                    "SELECT id FROM image_list_defs"
                    " WHERE builtin = 1 AND group_owner = ? ORDER BY id LIMIT 1",
                    (token,),
                ).fetchone()
                if winner:
                    return int(winner[0])
                continue
        _log.error(
            "[N-Guard] 建群内图片黑名单表失败：表名一路加长（6→64 位）仍冲突，"
            "群标识前缀=%s…（请改群备注或清理同名的自建表）",
            token[:8],
        )
        return 0


    async def ensure_global_list(self) -> int:
        """确保「全局拉黑」表存在（控制台全局上传的落点）。"""
        return await self.ensure_image_list(
            GLOBAL_LIST_NAME, global_scope=True, builtin=True
        )

    # ------------------------------------------------------------------
    # 条目
    # ------------------------------------------------------------------

    async def add_image_item(
        self,
        list_id: Any,
        digest: str,
        *,
        phash: str = "",
        note: str = "",
        source: str = "manual",
        source_ref: str = "",
    ) -> tuple[bool, str]:
        """往某张表加一条。返回 ``(是否写入, 原因)``。

        原因**必须**被调用方看到（不能只回一个 False）：``duplicate`` /
        ``bad_hash`` / ``not_ready``。本项目纪律：跳过与拒绝都要说清"为什么"。
        """
        if not self.ready:
            return False, "not_ready"
        token = str(digest or "").strip().lower()
        if not _HEX_RE.match(token):
            return False, "bad_hash"
        try:
            return await asyncio.to_thread(
                self._add_item, _as_int(list_id), token,
                str(phash or "").lower(), str(note or ""),
                str(source or "manual"), str(source_ref or ""),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 写图片黑名单条目失败：%s", type(exc).__name__)
            return False, "error"

    async def has_image_item(self, list_id: Any, digest: str) -> bool:
        """主键查询某张表是否已有这张图（供导入预演，避免全表读取）。"""
        if not self.ready:
            return False
        target_list = _as_int(list_id)
        token = str(digest or "").strip().lower()
        if target_list <= 0 or not token:
            return False
        try:
            return await asyncio.to_thread(self._has_image_item, target_list, token)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 查询图片黑名单条目失败：%s", type(exc).__name__)
            return False

    def _has_image_item(self, list_id: int, digest: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM image_list_items WHERE list_id = ? AND hash = ?",
                (list_id, digest),
            ).fetchone()
        return row is not None

    def _add_item(
        self, list_id: int, digest: str, phash: str, note: str,
        source: str, source_ref: str,
    ) -> tuple[bool, str]:
        if list_id <= 0:
            return False, "no_list"
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM image_list_items WHERE list_id = ? AND hash = ?",
                (list_id, digest),
            ).fetchone()
            if row:
                #: 已存在：**更新指纹/备注**（不新增行），并如实回 duplicate。
                self._conn.execute(
                    "UPDATE image_list_items SET"
                    "  phash = CASE WHEN ? <> '' THEN ? ELSE phash END,"
                    "  note  = CASE WHEN ? <> '' THEN ? ELSE note END"
                    " WHERE list_id = ? AND hash = ?",
                    (phash, phash, note, note, list_id, digest),
                )
                self._conn.commit()
                return False, "duplicate"
            self._conn.execute(
                "INSERT INTO image_list_items"
                " (list_id, hash, phash, note, source, source_ref, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (list_id, digest, phash, note, source, source_ref, time.time()),
            )
            self._conn.commit()
        return True, ""

    async def remove_image_item(self, list_id: Any, digest: str) -> int:
        if not self.ready:
            return 0
        token = str(digest or "").strip().lower()
        if not token:
            return 0
        try:
            return await asyncio.to_thread(self._remove_item, _as_int(list_id), token)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 删图片黑名单条目失败：%s", type(exc).__name__)
            return 0

    def _remove_item(self, list_id: int, digest: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM image_list_items WHERE list_id = ? AND hash = ?",
                (list_id, digest),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    async def remove_image_items_by_prefix(self, list_id: Any, prefix: str) -> int:
        """按**前缀**解除（一次清一族）。前缀必须是 ≥8 位十六进制 —— 过短会误删一大片。"""
        if not self.ready:
            return 0
        token = str(prefix or "").strip().lower()
        if len(token) < DEFAULT_MIN_PREFIX or not re.fullmatch(r"[0-9a-f]+", token):
            _log.warning("[N-Guard] 拒绝用非法前缀解除图片黑名单（需 %d+ 位十六进制）",
                         DEFAULT_MIN_PREFIX)
            return 0
        try:
            return await asyncio.to_thread(self._remove_prefix, _as_int(list_id), token)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 按前缀解除图片黑名单失败：%s", type(exc).__name__)
            return 0

    def _remove_prefix(self, list_id: int, prefix: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM image_list_items WHERE list_id = ? AND hash LIKE ?",
                (list_id, f"{prefix}%"),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    async def list_image_items(
        self, list_id: Any, *, limit: int = 200, offset: int = 0
    ) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._list_items, _as_int(list_id), max(1, _as_int(limit, 200)),
                max(0, _as_int(offset, 0)),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 列出图片黑名单条目失败：%s", type(exc).__name__)
            return []

    def _list_items(self, list_id: int, limit: int, offset: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT hash, phash, note, source, source_ref, created_at"
                " FROM image_list_items WHERE list_id = ?"
                " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (list_id, limit, offset),
            ).fetchall()
        return [
            {"hash": r[0], "phash": r[1], "note": r[2], "source": r[3],
             "source_ref": r[4], "created_at": r[5]}
            for r in rows
        ]

    async def count_image_items(self, list_id: Any) -> int:
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._count_items, _as_int(list_id))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 统计图片黑名单条目失败：%s", type(exc).__name__)
            return 0

    def _count_items(self, list_id: int) -> int:
        with self._lock:
            (count,) = self._conn.execute(
                "SELECT COUNT(*) FROM image_list_items WHERE list_id = ?", (list_id,)
            ).fetchone()
        return int(count or 0)

    # ------------------------------------------------------------------
    # 匹配
    # ------------------------------------------------------------------

    async def list_recent_image_items(self, limit: int = 100) -> list[dict[str, Any]]:
        """**跨表**取最近 N 条（面板列表用）。每条带上它所属表的 id / 名字 / 范围。

        为什么不是"先列所有表再逐表查"：那样要 N+1 次查询，而且排序
        （按时间倒序）只能在内存里做 —— 条目多的库会明显变慢。
        """
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._recent_items, max(1, _as_int(limit, 100))
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取图片黑名单列表失败：%s", type(exc).__name__)
            return []

    def _recent_items(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT i.hash, i.phash, i.note, i.source_ref, i.created_at,"
                "       d.id, d.name, d.global_scope, d.group_owner"
                " FROM image_list_items i"
                " JOIN image_list_defs d ON d.id = i.list_id"
                " ORDER BY i.created_at DESC, i.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for (digest, phash, note, source_ref, created_at,
             list_id, name, global_scope, group_owner) in rows:
            out.append({
                "hash": str(digest or ""),
                "phash": str(phash or ""),
                "note": str(note or ""),
                "source_ref": str(source_ref or ""),
                "created_at": float(created_at or 0.0),
                "list_id": int(list_id or 0),
                "list_name": str(name or ""),
                "scope": "*" if bool(global_scope) else str(group_owner or ""),
            })
        return out

    async def match_image_lists(
        self,
        *,
        group_ref: str,
        digest: str,
        phash: str = "",
        row_budget: int = MAX_MATCH_ROWS,
    ) -> list[dict[str, Any]]:
        """在本群**生效的表**里找命中，**每个命中表返回一项**（形状可直接喂决策层）。

        两轨与旧实现一致：**先精确**（哈希前缀）、**后感知**（汉明距离）。
        感知轨的两个参数**全部按表取**：``phash_enable`` 决定比不比、
        ``phash_max_distance`` 决定允许差多少位。**没有"跟随全局"这种间接层**
        —— 早期版本有，但那个"全局"其实藏在群策略里、面板看不到，
        用户看到的"跟随全局"和实际数值对不上（2026-10-22 当场质疑）。

        精确匹配通过主键查询已保存的完整指纹和前缀，覆盖全部生效条目。
        感知比对把 ``row_budget`` 作为每批读取条数并持续扫描全部条目。
        """
        if not self.ready:
            return []
        try:
            requested = _as_int(row_budget, 0)
            batch_size = requested if requested > 0 else MAX_MATCH_ROWS
            return await asyncio.to_thread(
                self._match, str(group_ref or ""), str(digest or "").strip().lower(),
                str(phash or "").strip().lower(), batch_size,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 匹配图片黑名单失败：%s", type(exc).__name__)
            return []

    def _match(
        self, group_ref: str, digest: str, phash: str, batch_size: int,
    ) -> list[dict[str, Any]]:
        from infra import perceptual

        batch_size = max(1, int(batch_size or MAX_MATCH_ROWS))
        with self._lock:
            #: ❗ 必须用 `_lists_for_group_locked`（已持锁），不能调加锁版本 —— 会死锁。
            defs = self._lists_for_group_locked(group_ref)
            if not defs:
                return []
            by_id = {int(d["id"]): d for d in defs}
            best: dict[int, dict[str, Any]] = {}
            # 主键是 (list_id, hash)。单张图最多 57 个前缀，查询量与条目总数无关。
            if len(digest) >= DEFAULT_MIN_PREFIX:
                prefixes = [digest[:n] for n in range(DEFAULT_MIN_PREFIX, min(64, len(digest)) + 1)]
                marks = ",".join("?" for _ in by_id)
                tokens = ",".join("?" for _ in prefixes)
                exact = self._conn.execute(
                    "SELECT list_id, hash FROM image_list_items"
                    f" WHERE list_id IN ({marks}) AND hash IN ({tokens})",
                    (*by_id, *prefixes),
                )
                for list_id, candidate in exact:
                    lid = int(list_id)
                    if lid not in best or len(candidate) > len(best[lid]["hash"]):
                        best[lid] = {**by_id[lid], "via": "exact", "distance": 0, "hash": candidate}

        # 精确命中的表已经确定。其余启用了感知比对的表按批扫描全部条目，不因单批大小漏检。
        ids = [lid for lid, d in by_id.items()
               if phash and lid not in best and d["phash_enable"] and d["phash_max_distance"] > 0]
        for lid in ids:
            info = by_id[lid]
            cursor_time: float | None = None
            cursor_hash = ""
            while True:
                with self._lock:
                    if cursor_time is None:
                        rows = self._conn.execute(
                            "SELECT hash, phash, created_at FROM image_list_items"
                            " WHERE list_id = ? AND phash <> ''"
                            " ORDER BY created_at DESC, hash DESC LIMIT ?",
                            (lid, batch_size),
                        ).fetchall()
                    else:
                        rows = self._conn.execute(
                            "SELECT hash, phash, created_at FROM image_list_items"
                            " WHERE list_id = ? AND phash <> ''"
                            " AND (created_at < ? OR (created_at = ? AND hash < ?))"
                            " ORDER BY created_at DESC, hash DESC LIMIT ?",
                            (lid, cursor_time, cursor_time, cursor_hash, batch_size),
                        ).fetchall()
                if not rows:
                    break
                for raw_hash, stored, created_at in rows:
                    distance = perceptual.distance(str(stored), phash)
                    if distance <= int(info["phash_max_distance"]):
                        current = best.get(lid)
                        if current is None or distance < int(current.get("distance") or 0):
                            best[lid] = {**info, "via": "phash", "distance": distance, "hash": str(raw_hash)}
                if len(rows) < batch_size:
                    break
                cursor_hash = str(rows[-1][0])
                cursor_time = float(rows[-1][2])
        #: 排序：命中距更小优先（冲突时调用方只看第一条也能拿到最像的那个）
        return sorted(best.values(), key=lambda d: (int(d.get("distance") or 0), int(d["id"])))


# ---------------------------------------------------------------------------
# 一次性迁移：旧 image_blacklist → 新三表
# ---------------------------------------------------------------------------

#: 幂等标记（与 ``KV_WORDLISTS_V2_MIGRATED`` 同一套做法：放在 ``kv`` 表里）。
KV_IMAGE_LISTS_V1 = "image_lists_v1_migrated"


def _ensure_def_row(
    conn: Any, name: str, *, global_scope: bool, builtin: bool, group_owner: str = ""
) -> int:
    """建表（已存在就取 id）。**迁移专用**：不写 targets，调用方自己加。"""
    row = conn.execute("SELECT id FROM image_list_defs WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row[0])
    now = time.time()
    cur = conn.execute(
        "INSERT INTO image_list_defs"
        " (name, enabled, recall, notify, warn, mute, mute_seconds,"
        "  severity, global_scope, builtin, group_owner,"
        "  phash_max_distance, created_at, updated_at, phash_enable)"
        " VALUES (?,1,1,0,0,0,600,10,?,?,?,?,?,?,1)",
        (name, 1 if global_scope else 0, 1 if builtin else 0, group_owner,
         DEFAULT_PHASH_DISTANCE, now, now),
    )
    return int(cur.lastrowid or 0)


def migrate_image_lists_v1(conn: Any) -> dict:
    """把旧 ``image_blacklist`` 搬进三表。**幂等**、**失败不影响启动**。

    返回如实的结果字典（启动自检会读它）：
    ``{"migrated": bool, "lists": int, "items": int, "skipped": int, "details": [...]}``。
    """
    report: dict[str, Any] = {
        "migrated": False, "lists": 0, "items": 0, "skipped": 0, "details": [],
    }
    try:
        marker = conn.execute(
            "SELECT 1 FROM kv WHERE key = ?", (KV_IMAGE_LISTS_V1,)
        ).fetchone()
        if marker is not None:
            return report  # 已经搬过：什么都不做（幂等）

        now = time.time()
        #: 全新库也要有「全局拉黑」这张表 —— 否则控制台的全局上传没有落点。
        global_id = _ensure_def_row(
            conn, GLOBAL_LIST_NAME, global_scope=True, builtin=True
        )
        if global_id:
            report["lists"] += 1

        has_old = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='image_blacklist'"
        ).fetchone()
        if has_old:
            rows = conn.execute(
                "SELECT hash, scope, created_at, note, phash, source_ref"
                " FROM image_blacklist"
            ).fetchall()
            group_ids: dict[str, int] = {}
            for raw_hash, scope, created_at, note, phash, source_ref in rows:
                token = str(raw_hash or "").strip().lower()
                if not _HEX_RE.match(token):
                    #: 老库里出现过不是 64 位十六进制的行（历史手写/前缀）。
                    #: **不静默丢**：计数 + 在 details 里说清，让人能去核对。
                    report["skipped"] += 1
                    report["details"].append(
                        "跳过一条非法哈希（%d 位）：%s…" % (len(token), token[:12])
                    )
                    continue
                scope_token = str(scope or "").strip()
                if not scope_token or scope_token == "*":
                    list_id = global_id
                else:
                    list_id = group_ids.get(scope_token, 0)
                    if not list_id:
                        list_id = _ensure_def_row(
                            conn,
                            GROUP_LIST_PREFIX + scope_token,
                            global_scope=False,
                            builtin=True,
                            group_owner=scope_token,
                        )
                        if list_id:
                            conn.execute(
                                "INSERT OR IGNORE INTO image_list_targets"
                                " (list_id, group_ref) VALUES (?,?)",
                                (list_id, scope_token),
                            )
                            group_ids[scope_token] = list_id
                            report["lists"] += 1
                if not list_id:
                    report["skipped"] += 1
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO image_list_items"
                    " (list_id, hash, phash, note, source, source_ref, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (
                        list_id, token, str(phash or "").lower(),
                        str(note or ""), "migrated", str(source_ref or ""),
                        float(created_at or now),
                    ),
                )
                report["items"] += 1

        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
            (KV_IMAGE_LISTS_V1, "%d/%d" % (report["lists"], report["items"])),
        )
        conn.commit()
        report["migrated"] = True
        if report["items"] or report["skipped"]:
            _log.warning(
                "[N-Guard] 图片黑名单已迁到分表模型：%d 张表 / %d 条；跳过 %d 条"
                "（旧表 image_blacklist 保留未删）",
                report["lists"], report["items"], report["skipped"],
            )
        return report
    except Exception as exc:  # noqa: BLE001 迁移失败不许影响启动
        _log.warning("[N-Guard] 图片黑名单迁移失败（旧表保持原样）：%s", type(exc).__name__)
        return report

#: v2 标记：阈值落值 + 群表改名 + 同群去重 + 群唯一索引。
#: 与 v1 **分开记**：v1 可能在上一个版本已经打过标记，那时还没有这四件事。
KV_IMAGE_LISTS_V2 = "image_lists_v2_migrated"


def _unique_name(conn: Any, base: str, tag: int) -> str:
    """给"被降级的重复表"找一个不撞的名字（``tag`` 用表 id，天然唯一）。"""
    for attempt in range(20):
        candidate = "%s（重复 #%d%s）" % (
            base[:60], tag, "" if attempt == 0 else "-%d" % attempt
        )
        row = conn.execute(
            "SELECT 1 FROM image_list_defs WHERE name = ?", (candidate,)
        ).fetchone()
        if row is None:
            return candidate
    return "%s（重复 #%d-%d）" % (base[:48], tag, int(time.time() * 1000) % 100000)


def migrate_image_lists_v2(conn: Any) -> dict:
    """v0.68.0 收尾：**阈值落值 / 群表改名 / 同群去重 / 群唯一索引**。

    **幂等**（kv 标记 + 每一步都只在"确实需要"时才写）；**失败不影响启动**
    （捕获异常、只记 warning，旧数据保持原样）。

    为什么这四件事必须一起做：

    * ``phash_max_distance = -1`` 原语义是"跟随全局"，而那个"全局"其实是
      ``group_policies`` 里的**分群值** —— 设置页根本看不到它。于是面板上写着
      "跟随全局"、用户却找不到可跟的值（2026-10-22 当场质疑）。用户拍板
      「值一律 16」，这里统一落成具体数字，从此**看到什么就是什么**。
    * 群表名从 ``群内拉黑 · <完整 openid>`` 改成
      ``群内拉黑 · <群备注>（<openid 后 6 位>）``。备注取 ``group_bindings.label``
      （**用户自己填的**），刻意不用平台群名 —— 群名会被群主改。
    * 名字一旦可变，**幂等就只能靠 ``(builtin, group_owner)``** ⇒ 必须补唯一索引。
      而建索引前**必须先合并**老库里可能已存在的同群重复表，否则
      ``CREATE UNIQUE INDEX`` 直接抛错。⚠️ 这条索引**不能写进 ``_SCHEMA``**：
      ``executescript`` 在 ``_migrate`` **之前**跑，老库有重复行时会整块失败
      ⇒ store 变 not ready（全新库永远测不出来）。
    """
    report: dict[str, Any] = {
        "migrated": False, "distances": 0, "renamed": 0, "merged": 0,
        "labelled": 0, "indexed": False, "details": [],
    }
    try:
        marker = conn.execute(
            "SELECT 1 FROM kv WHERE key = ?", (KV_IMAGE_LISTS_V2,)
        ).fetchone()
        if marker is not None:
            return report  # 已经做过：什么都不动（幂等）

        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(image_list_defs)")}
        if "phash_enable" not in cols:
            #: 列还没补上（`_migrate` 里那步失败了）⇒ **什么都不做**，
            #: 也不能打标记（下一次启动还要再试）。
            report["details"].append("image_list_defs 缺 phash_enable 列，v2 迁移跳过")
            _log.warning("[N-Guard] 图片黑名单 v2 迁移跳过：缺 phash_enable 列")
            return report

        now = time.time()

        # -- 1) 阈值落值：-1 / NULL 一律 16 ---------------------------------
        cur = conn.execute(
            "UPDATE image_list_defs SET phash_max_distance = ?, updated_at = ?"
            " WHERE phash_max_distance IS NULL OR phash_max_distance < 0",
            (DEFAULT_PHASH_DISTANCE, now),
        )
        report["distances"] = int(cur.rowcount or 0)
        if report["distances"]:
            _log.warning(
                "[N-Guard] 图片黑名单：%d 张表的「跟随全局」阈值已落成具体值 16"
                "（原 -1 的语义依赖群策略，而那个值在面板上不存在）",
                report["distances"],
            )

        # -- 2) 同群重复表：保留条目最多的那张，其余**降级**（不删数据）-------
        dups = conn.execute(
            "SELECT group_owner FROM image_list_defs"
            " WHERE builtin = 1 AND group_owner <> ''"
            " GROUP BY group_owner HAVING COUNT(*) > 1"
        ).fetchall()
        for (owner,) in dups:
            rows = conn.execute(
                "SELECT d.id, d.name,"
                " (SELECT COUNT(*) FROM image_list_items i WHERE i.list_id = d.id)"
                " FROM image_list_defs d"
                " WHERE d.builtin = 1 AND d.group_owner = ?"
                " ORDER BY 3 DESC, d.id ASC",
                (str(owner),),
            ).fetchall()
            keep = int(rows[0][0])
            for list_id, name, count in rows[1:]:
                lid = int(list_id)
                new_name = _unique_name(conn, str(name or ""), lid)
                conn.execute(
                    "UPDATE image_list_defs SET name = ?, builtin = 0, enabled = 0,"
                    " updated_at = ? WHERE id = ?",
                    (new_name, now, lid),
                )
                report["merged"] += 1
                report["details"].append(
                    "同群重复表：群 %s… 保留 id=%d，把 id=%d（%d 条）改名为「%s」并停用"
                    % (str(owner)[:8], keep, lid, int(count or 0), new_name)
                )
            _log.warning(
                "[N-Guard] 图片黑名单：群 %s… 有 %d 张默认表，已保留 id=%d、"
                "其余降级为停用的普通表（**数据没删**，可在面板里确认后删除）",
                str(owner)[:8], len(rows), keep,
            )

        # -- 3) 群表改名（超过 20 条就说明现场很乱，如实计数）----------------
        rows = conn.execute(
            "SELECT id, group_owner, name FROM image_list_defs"
            " WHERE builtin = 1 AND group_owner <> '' ORDER BY id"
        ).fetchall()
        for list_id, owner, old_name in rows:
            lid = int(list_id)
            label = _label_for_owner(conn, str(owner))
            if label:
                report["labelled"] += 1
            wanted = str(old_name or "")
            for id_len in _ID_LEN_LADDER:
                candidate = group_list_name(str(owner), label, id_len=id_len)
                if candidate == wanted:
                    break
                taken = conn.execute(
                    "SELECT id FROM image_list_defs WHERE name = ? AND id <> ?",
                    (candidate, lid),
                ).fetchone()
                if taken is None:
                    wanted = candidate
                    break
            if wanted == str(old_name or "") or not wanted:
                continue
            try:
                conn.execute(
                    "UPDATE image_list_defs SET name = ?, updated_at = ? WHERE id = ?",
                    (wanted, now, lid),
                )
                report["renamed"] += 1
            except sqlite3.IntegrityError:
                report["details"].append(
                    "表 id=%d 改名失败（撞名），保留原名「%s」" % (lid, old_name)
                )

        # -- 4) 群唯一索引（**去重之后**才建；只在迁移里建，不进 `_SCHEMA`）----
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_image_list_group_owner"
            " ON image_list_defs(group_owner)"
            " WHERE builtin = 1 AND group_owner <> ''"
        )
        report["indexed"] = True

        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
            (KV_IMAGE_LISTS_V2, "%d/%d/%d" % (
                report["distances"], report["renamed"], report["merged"])),
        )
        conn.commit()
        report["migrated"] = True
        if report["renamed"] or report["merged"] or report["labelled"]:
            _log.info(
                "[N-Guard] 图片黑名单 v2 迁移完成：改名 %d 张（其中 %d 张用了群备注）、"
                "合并同群重复 %d 组、阈值落值 %d 张",
                report["renamed"], report["labelled"], report["merged"],
                report["distances"],
            )
        return report
    except Exception as exc:  # noqa: BLE001 迁移失败绝不影响启动
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        _log.warning("[N-Guard] 图片黑名单 v2 迁移失败（原数据保持原样）：%s",
                     type(exc).__name__)
        return report


__all__ = [
    "GLOBAL_LIST_NAME",
    "GROUP_ID_SUFFIX",
    "GROUP_LIST_PREFIX",
    "ImageListMixin",
    "KV_IMAGE_LISTS_V1",
    "KV_IMAGE_LISTS_V2",
    "MAX_MATCH_ROWS",
    "group_list_name",
    "migrate_image_lists_v1",
    "migrate_image_lists_v2",
]
