"""新词表系统的持久化 —— ``word_list_defs`` / ``word_list_targets`` / ``word_list_entries``。

背景（唯一依据：``deliverables/词表系统设计-v0.64.0-2026-10-13.md`` §4）
--------------------------------------------------------------------
旧模型把词表写死成三种 ``kind``（blacklist / sensitive / danger）塞在一张
``word_lists`` 表里，**生效群**与**后果**散落在分群开关上。新模型把"词表"
做成**可以自己建的实体**：每份表自带 生效群 / 动作 / 词条。

因此是三张表，不是一张：

* ``word_list_defs``    —— 词表定义（一行一份表：名字 / 后果 / 生效范围…）；
* ``word_list_targets`` —— 生效群（多选，"仅这些群"时用）；
* ``word_list_entries`` —— 词条（``(list_id, word)`` 主键）。

建表语句**不在本文件** —— schema 由 :mod:`infra.storage` 的 ``_SCHEMA`` 单点拥有
（两处各写一份必然漂移，而漂移的后果是"表结构对不上但没人知道"）。
本文件负责：**读写 + 迁移**。

迁移（:func:`migrate_wordlists_v2`）
----------------------------------
旧的 ``word_lists`` **保留不删**（回退用）。首次打开老库时：

1. 建 3 份内置表（黑名单 / 敏感词 **全局**；危险词 ``global_scope=0``）；
2. 把旧词条按 ``kind`` 搬进对应表；
3. 黑名单 / 敏感词按旧词条的 ``scope`` 定生效范围（``'*'`` → 全局；``<群>`` → 只选该群）；
4. **通用兜底**：危险词的生效范围由旧的 ``danger_words_enable`` 决定（只有显式开过的
   群才进 ``targets``，**不是全局**），并按 ``danger_direct_recall/mute/mute_seconds``
   的取值**分组**（同值并入同一份表）；``blacklist_direct_recall`` 置 1 的群另建
   一份独立的黑名单表。

★ 迁移的唯一判据是**行为不变** —— 每个群升级前后的实际行为必须一致。基准一律取
**旧系统的 ``EffectivePolicy`` 默认值**（不是新内置表的配置，理由见 :data:`_DANGER_BASELINE`）。
用一个 ``kv`` 标记保证幂等。

⚠️ 迁移标记的语义是"**已经搬过了**"（存在即算数），因此失败时**不写标记** ——
下次启动会重试；而所有插入都用 ``INSERT OR IGNORE``，重试是安全的。

线程模型
--------
与其它 ``infra/storage_*.py`` 一致：``asyncio.to_thread`` 包同步实现 + 宿主的一把锁。
**读方法不抛**（返回空并记 warning）；``upsert_def`` 例外 —— 名字冲突 / 参数非法
要**抛 ``ValueError``**，好让上层给用户一句人话而不是静默失败。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable, Mapping

from core.log import get_logger
from core.wordlist_detectors import (
    DETECTOR_ID_CARD_18,
    DETECTOR_KEYWORD,
    ID_CARD_TABLE_NAME,
)
from infra.storage_hashes import SCOPE_GLOBAL
from infra.storage_words import (
    KV_WORDLIST_VERSION,
    WORD_KIND_BLACKLIST,
    WORD_KIND_DANGEROUS,
    WORD_KIND_SENSITIVE,
    _clean_words,
)

_log = get_logger()

#: 迁移幂等标记（``kv`` 表里的一行）。**存在即算"已迁移"**。
KV_WORDLISTS_V2_MIGRATED = "wordlists_v2_migrated"

#: ``list_entries`` 单页上限（与面板一拍能显示的行数对齐）。
MAX_ENTRY_LIMIT = 500

#: 迁移写进去的词条来源标记（与 'manual' / 'import' 区分，便于事后追溯）。
ENTRY_SOURCE_MIGRATED = "migrate"


def _require_keyword_list(conn: Any, list_id: int, action: str) -> None:
    row = conn.execute(
        "SELECT detector_type FROM word_list_defs WHERE id = ?", (int(list_id),)
    ).fetchone()
    if row is None:
        return
    detector = str(row[0] or DETECTOR_KEYWORD).strip() or DETECTOR_KEYWORD
    if detector != DETECTOR_KEYWORD:
        raise ValueError(f"内置规则不支持{action}词条")

#: 内置表字段依次为旧 kind、名称、撤回、通知、禁言、禁言时长、严重度、全局生效。
#:
#: ⚠️ **危险词的 ``global_scope`` 是 0**（不是 1）：旧默认 ``danger_words_enable=False``
#: ⇒ 只有**显式开过总闸**的群才该拦危险词，它的 ``targets`` 在迁移第 2 步填。
#: 黑名单 / 敏感词的旧默认是 True ⇒ 全局（``global_scope=1``）。
BUILTIN_LISTS: tuple[tuple[Any, ...], ...] = (
    (WORD_KIND_BLACKLIST, "黑名单", 1, 1, 0, 600, 10, 1),
    (WORD_KIND_SENSITIVE, "敏感词", 0, 1, 0, 600, 10, 1),
    (WORD_KIND_DANGEROUS, "危险词", 1, 0, 1, 600, 10, 0),
)

#: 旧 ``word_lists.kind`` → 内置词表名。
_BUILTIN_NAME_BY_KIND: Mapping[str, str] = {
    str(kind): str(name) for kind, name, *_ in BUILTIN_LISTS
}

#: 迁移要看的旧分群字段。
F_BLACKLIST_DIRECT_RECALL = "blacklist_direct_recall"
F_DANGER_WORDS_ENABLE = "danger_words_enable"
F_DANGER_DIRECT_RECALL = "danger_direct_recall"
F_DANGER_DIRECT_MUTE = "danger_direct_mute"
F_DANGER_MUTE_SECONDS = "danger_mute_seconds"
#: 旧的分群词表通道开关 —— 不参与建表，但**要如实报告**"曾把它关掉的群"（见 §11：
#: 新模型不支持"排除这些群"，那些群升级后会开始生效，属已知能力回退）。
F_BLACKLIST_WORDS_ENABLE = "blacklist_words_enable"
F_SENSITIVE_WORDS_ENABLE = "sensitive_words_enable"
_MIGRATION_FIELDS: tuple[str, ...] = (
    F_BLACKLIST_DIRECT_RECALL,
    F_DANGER_WORDS_ENABLE,
    F_DANGER_DIRECT_RECALL,
    F_DANGER_DIRECT_MUTE,
    F_DANGER_MUTE_SECONDS,
    F_BLACKLIST_WORDS_ENABLE,
    F_SENSITIVE_WORDS_ENABLE,
)

#: 危险词的**旧默认取值** ``(recall, mute, seconds)``。
#:
#: ★ 基准是"**旧系统的 EffectivePolicy 默认值**"，**不是**"新内置表的配置"（§4.2 规则 2）。
#: 取这组值的群并入内置「危险词」表；取其它值的群各建一份（同值合并）。
#: （口径修正来自主理人 2026-10-13 裁定：用"与内置表一致 ⇒ 不建表"在"没有群开过
#:  danger"的机器上会让**全局**危险词表对所有群生效 = 静默放大处置范围。）
_DANGER_BASELINE: tuple[bool, bool, int] = (True, True, 600)


def _truthy(value: Any, default: bool) -> bool:
    """把库里的值（``'1'``/``'0'``/``''``）判成布尔。缺值（``None``）取 ``default``。"""
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("", "none", "null"):
        return default
    return text not in ("0", "false", "no", "off")


def _to_int(value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


class WordListDefMixin:
    """``word_list_*`` 三张表的读写。宿主 ``SqliteStore`` 提供 ``_conn``/``_lock``。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # ------------------------------------------------------------------
    # 定义（word_list_defs）
    # ------------------------------------------------------------------

    async def list_defs(self) -> list[dict]:
        """列出**全部**词表定义（每项含 ``targets`` 与 ``entry_count``）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._query_defs, "", ())
        except Exception as exc:
            _log.warning("[N-Guard] 读取词表定义失败：%s", type(exc).__name__)
            return []

    async def get_def(self, list_id: int) -> dict | None:
        """读一份词表定义；不存在返回 ``None``。"""
        if not self.ready:
            return None
        try:
            rows = await asyncio.to_thread(
                self._query_defs, "WHERE d.id = ?", (int(list_id),)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取词表定义失败：%s", type(exc).__name__)
            return None
        return rows[0] if rows else None

    async def defs_for_group(self, group_ref: str) -> list[dict]:
        """★ **判定层唯一入口**：某个群当前生效的词表。

        判据（设计 §2 闸门 5/6）：``enabled=1`` **且**（``global_scope=1``
        或 ``group_ref`` 在该表的 targets 里）。

        ``global_scope=0`` 且 targets 为空 ⇒ **该表对任何群都不返回**
        （= "一个群都没选 = 完全不生效"，设计 §2 闸门 6）。
        """
        if not self.ready:
            return []
        group = str(group_ref or "").strip()
        if not group:
            return []
        try:
            return await asyncio.to_thread(
                self._query_defs,
                "WHERE d.enabled = 1 AND (d.global_scope = 1 OR EXISTS ("
                " SELECT 1 FROM word_list_targets t"
                " WHERE t.list_id = d.id AND t.group_ref = ?))",
                (group,),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取群生效词表失败：%s", type(exc).__name__)
            return []

    async def upsert_def(
        self,
        *,
        list_id: int | None = None,
        name: str,
        enabled: bool = True,
        recall: bool = False,
        warn: bool = False,
        notify: bool = False,
        mute: bool = False,
        mute_seconds: int = 600,
        severity: int = 10,
        global_scope: bool = True,
        builtin: bool | None = None,
        match_level: int | None = None,
        ocr_image_text: bool | None = None,
    ) -> int:
        """新建（``list_id=None``）或更新一份词表定义；返回 ``list_id``。

        Args:
            match_level: 这张表自己的**匹配档位**（0–3）；``None`` = 不改动
                （新建时落 ``-1`` = 跟随全局）。★ 用 ``None`` 而不是 ``-1``
                表达"不动"，是因为调用方忘了传时**不能**把用户设过的档位冲掉 ——
                那正是本项目踩过的"改了面板没生效/被静默重置"。
            ocr_image_text: 是否参与图片文字本地 OCR；``None`` = 不改动，
                新建时落 0。默认 0 保证老调用方/测试升级后行为不变。

        Raises:
            ValueError: 名字为空 / 名字已被别的词表占用 / 要更新的词表不存在。
                **必须抛**（而不是静默）—— 上层要拿它给用户一句人话。
            RuntimeError: 存储未就绪。
        """
        label = str(name or "").strip()
        if not label:
            raise ValueError("词表名不能为空")
        if not self.ready:
            raise RuntimeError("存储未就绪，无法保存词表")
        return await asyncio.to_thread(
            self._upsert_def,
            None if list_id is None else int(list_id),
            label,
            bool(enabled),
            bool(recall),
            bool(warn),
            bool(notify),
            bool(mute),
            max(0, int(mute_seconds or 0)),
            int(severity or 0),
            bool(global_scope),
            None if builtin is None else bool(builtin),
            None if match_level is None else int(match_level),
            None if ocr_image_text is None else bool(ocr_image_text),
        )

    async def delete_def(self, list_id: int) -> int:
        """删一份词表，**连同 targets / entries 一起删**；返回被删的**词条数**。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._delete_def, int(list_id))
        except ValueError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 删除词表失败：%s", type(exc).__name__)
            return 0

    async def set_targets(self, list_id: int, group_refs: Iterable[str]) -> int:
        """**整体替换**某词表的生效群；返回写入的群数（去重、去空后）。"""
        if not self.ready:
            return 0
        refs: list[str] = []
        seen: set[str] = set()
        for item in group_refs or ():
            token = str(item or "").strip()
            if token and token not in seen:
                seen.add(token)
                refs.append(token)
        try:
            await asyncio.to_thread(self._set_targets, int(list_id), refs)
        except Exception as exc:
            _log.warning("[N-Guard] 写入词表生效群失败：%s", type(exc).__name__)
            return 0
        return len(refs)

    # ------------------------------------------------------------------
    # 词条（word_list_entries）
    # ------------------------------------------------------------------

    async def add_entries(
        self, list_id: int, words: Iterable[str], *, source: str = "manual"
    ) -> int:
        """**追加**词条（重复的跳过）；返回**实际新增**的条数。"""
        cleaned = _clean_words(words)
        if not self.ready or not cleaned:
            return 0
        try:
            return await asyncio.to_thread(
                self._add_entries, int(list_id), cleaned, str(source or "manual")[:64]
            )
        except ValueError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 写入词条失败：%s", type(exc).__name__)
            return 0

    async def remove_entry(self, list_id: int, word: str) -> int:
        """删一条词；返回被删行数（0 = 本来就没有）。"""
        token = str(word or "").strip()
        if not self.ready or not token:
            return 0
        try:
            return await asyncio.to_thread(self._remove_entry, int(list_id), token)
        except ValueError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 删除词条失败：%s", type(exc).__name__)
            return 0

    async def list_entries(
        self,
        list_id: int,
        *,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
    ) -> tuple[list[dict], int]:
        """分页列出某词表的词条，返回 ``(行, 总数)``。``limit`` 会被钳到 1..500。"""
        if not self.ready:
            return [], 0
        try:
            return await asyncio.to_thread(
                self._list_entries,
                int(list_id),
                max(0, int(offset)),
                max(1, min(MAX_ENTRY_LIMIT, int(limit))),
                str(query or "").strip(),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 分页列出词条失败：%s", type(exc).__name__)
            return [], 0

    async def count_entries_by_list(self) -> Mapping[int, int]:
        """每份词表的词条数（面板列表页用），``{list_id: count}``。"""
        if not self.ready:
            return {}
        try:
            return await asyncio.to_thread(self._count_entries_by_list)
        except Exception as exc:
            _log.warning("[N-Guard] 统计词条数失败：%s", type(exc).__name__)
            return {}

    async def replace_entries(
        self, list_id: int, words: Iterable[str], *, source: str = "import"
    ) -> tuple[int, int]:
        """**整体替换**某词表的词条；返回 ``(写入数, 删除数)``。"""
        cleaned = _clean_words(words)
        if not self.ready:
            return 0, 0
        try:
            return await asyncio.to_thread(
                self._replace_entries, int(list_id), cleaned, str(source or "import")[:64]
            )
        except ValueError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 替换词条失败：%s", type(exc).__name__)
            return 0, 0

    # ------------------------------------------------------------------
    # 同步实现（在 to_thread 里跑；调用方已保证 ready）
    # ------------------------------------------------------------------

    #: 定义表的列顺序 —— 与 :func:`_def_row` 必须一致。
    #: ★ ``warn`` 放在**末尾**：与 ``_SCHEMA`` 的建表列序、``_migrate`` 的
    #: ``ALTER TABLE ADD COLUMN`` 追加顺序一致（三处必须同序，否则 fresh/升级两条路对不上）。
    _DEF_COLS = (
        "d.id, d.name, d.enabled, d.recall, d.notify, d.mute,"
        " d.mute_seconds, d.severity, d.global_scope,"
        " d.builtin, d.created_at, d.updated_at, d.warn, d.match_level,"
        " d.ocr_image_text, d.detector_type"
    )

    def _query_defs(self, where: str, params: tuple) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {self._DEF_COLS} FROM word_list_defs d {where} ORDER BY d.id",
                params,
            ).fetchall()
            targets: dict[int, list[str]] = {}
            for lid, gref in self._conn.execute(
                "SELECT list_id, group_ref FROM word_list_targets ORDER BY group_ref"
            ).fetchall():
                targets.setdefault(int(lid), []).append(str(gref))
            counts = {
                int(lid): int(cnt)
                for lid, cnt in self._conn.execute(
                    "SELECT list_id, COUNT(*) FROM word_list_entries GROUP BY list_id"
                ).fetchall()
            }
        return [
            _def_row(row, targets.get(int(row[0]), []), counts.get(int(row[0]), 0))
            for row in rows
        ]

    def _upsert_def(
        self,
        list_id: int | None,
        name: str,
        enabled: bool,
        recall: bool,
        warn: bool,
        notify: bool,
        mute: bool,
        mute_seconds: int,
        severity: int,
        global_scope: bool,
        builtin: bool | None,
        match_level: int | None,
        ocr_image_text: bool | None,
    ) -> int:
        now = time.time()
        with self._lock:
            clash = self._conn.execute(
                "SELECT id FROM word_list_defs WHERE name = ?", (name,)
            ).fetchone()
            if list_id is None:
                if clash is not None:
                    raise ValueError(f"词表名已存在：{name}")
                cursor = self._conn.execute(
                    "INSERT INTO word_list_defs (name, enabled, recall, warn,"
                    " notify, mute, mute_seconds, severity, global_scope,"
                    " builtin, created_at, updated_at, match_level, ocr_image_text)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        name, int(enabled), int(recall), int(warn),
                        int(notify), int(mute), mute_seconds,
                        severity, int(global_scope), int(bool(builtin)), now, now,
                        -1 if match_level is None else int(match_level),
                        int(bool(ocr_image_text)),
                    ),
                )
                new_id = int(cursor.lastrowid)
            else:
                existing = self._conn.execute(
                    "SELECT builtin, match_level, ocr_image_text, detector_type, name"
                    " FROM word_list_defs WHERE id = ?",
                    (list_id,),
                ).fetchone()
                if existing is None:
                    raise ValueError(f"词表不存在：{list_id}")
                if clash is not None and int(clash[0]) != list_id:
                    raise ValueError(f"词表名已存在：{name}")
                detector = (
                    str(existing[3] or DETECTOR_KEYWORD).strip() or DETECTOR_KEYWORD
                )
                if detector != DETECTOR_KEYWORD and name != str(existing[4] or ""):
                    raise ValueError("内置规则名称不能修改")
                # 更新时 ``builtin`` 传 None ⇒ 保持原值（用户改名/改配置不该抹掉来历）
                keep_builtin = int(existing[0]) if builtin is None else int(builtin)
                #: ``match_level`` 传 None ⇒ **保持原值**（不许因为"这次没提到它"
                #: 就把用户设过的档位冲回 -1）。
                keep_level = (
                    int(existing[1]) if match_level is None else int(match_level)
                )
                keep_ocr = (
                    int(existing[2]) if ocr_image_text is None else int(bool(ocr_image_text))
                )
                if detector != DETECTOR_KEYWORD:
                    keep_level = -1
                    keep_ocr = 1
                self._conn.execute(
                    "UPDATE word_list_defs SET name=?, enabled=?, recall=?,"
                    " warn=?, notify=?, mute=?, mute_seconds=?,"
                    " severity=?, global_scope=?, builtin=?, match_level=?,"
                    " ocr_image_text=?, updated_at=? WHERE id=?",
                    (
                        name, int(enabled), int(recall), int(warn),
                        int(notify), int(mute), mute_seconds,
                        severity, int(global_scope), keep_builtin, keep_level,
                        keep_ocr, now, list_id,
                    ),
                )
                new_id = list_id
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return new_id

    def _delete_def(self, list_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT detector_type FROM word_list_defs WHERE id = ?", (list_id,)
            ).fetchone()
            if row is not None and (
                str(row[0] or DETECTOR_KEYWORD).strip() or DETECTOR_KEYWORD
            ) != DETECTOR_KEYWORD:
                raise ValueError("内置规则不能删除")
            removed = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_list_entries WHERE list_id = ?", (list_id,)
                ).fetchone()[0]
            )
            self._conn.execute(
                "DELETE FROM word_list_entries WHERE list_id = ?", (list_id,)
            )
            self._conn.execute(
                "DELETE FROM word_list_targets WHERE list_id = ?", (list_id,)
            )
            self._conn.execute("DELETE FROM word_list_defs WHERE id = ?", (list_id,))
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return removed

    def _set_targets(self, list_id: int, refs: list[str]) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM word_list_targets WHERE list_id = ?", (list_id,)
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO word_list_targets (list_id, group_ref) VALUES (?,?)",
                [(list_id, ref) for ref in refs],
            )
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()

    def _add_entries(self, list_id: int, words: list[str], source: str) -> int:
        now = time.time()
        with self._lock:
            _require_keyword_list(self._conn, list_id, "添加")
            before = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_list_entries WHERE list_id = ?", (list_id,)
                ).fetchone()[0]
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO word_list_entries"
                " (list_id, word, enabled, source, created_at) VALUES (?,?,1,?,?)",
                [(list_id, word, source, now) for word in words],
            )
            after = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_list_entries WHERE list_id = ?", (list_id,)
                ).fetchone()[0]
            )
            changed = max(0, after - before)
            if changed:
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return changed

    def _remove_entry(self, list_id: int, word: str) -> int:
        with self._lock:
            _require_keyword_list(self._conn, list_id, "删除")
            cursor = self._conn.execute(
                "DELETE FROM word_list_entries WHERE list_id = ? AND word = ?",
                (list_id, word),
            )
            removed = int(cursor.rowcount or 0)
            if removed:
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return removed

    def _list_entries(
        self, list_id: int, offset: int, limit: int, query: str
    ) -> tuple[list[dict], int]:
        where = "list_id = ?"
        params: list[Any] = [list_id]
        if query:
            # 转义 LIKE 通配符 —— 否则用户搜 "%" 会捞整表（与 storage_words 同规矩）
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND word LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM word_list_entries WHERE {where}", params
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                "SELECT word, enabled, source, created_at FROM word_list_entries"
                f" WHERE {where} ORDER BY word LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return (
            [
                {
                    "word": str(r[0] or ""),
                    "enabled": bool(r[1]),
                    "source": str(r[2] or ""),
                    "created_at": float(r[3] or 0.0),
                }
                for r in rows
            ],
            total,
        )

    def _count_entries_by_list(self) -> dict[int, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT list_id, COUNT(*) FROM word_list_entries GROUP BY list_id"
            ).fetchall()
        return {int(lid): int(cnt) for lid, cnt in rows}

    def _replace_entries(
        self, list_id: int, words: list[str], source: str
    ) -> tuple[int, int]:
        now = time.time()
        with self._lock:
            _require_keyword_list(self._conn, list_id, "替换")
            removed = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_list_entries WHERE list_id = ?", (list_id,)
                ).fetchone()[0]
            )
            self._conn.execute(
                "DELETE FROM word_list_entries WHERE list_id = ?", (list_id,)
            )
            self._conn.executemany(
                "INSERT INTO word_list_entries"
                " (list_id, word, enabled, source, created_at) VALUES (?,?,1,?,?)",
                [(list_id, word, source, now) for word in words],
            )
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return len(words), removed


def _def_row(row: Any, targets: list[str], entry_count: int) -> dict:
    """把定义表一行翻译成对外 dict（布尔化 0/1，挂上 targets / entry_count）。"""
    return {
        "id": int(row[0]),
        "name": str(row[1] or ""),
        "enabled": bool(row[2]),
        "recall": bool(row[3]),
        "notify": bool(row[4]),
        "mute": bool(row[5]),
        "mute_seconds": int(row[6] or 0),
        "severity": int(row[7] or 0),
        "global_scope": bool(row[8]),
        "builtin": bool(row[9]),
        "created_at": float(row[10] or 0.0),
        "updated_at": float(row[11] or 0.0),
        #: ★ 词表第 4 类后果：群内通知（在群里说一句）。缺列的旧库由迁移补 0 ⇒ 这里恒为 bool。
        "warn": bool(row[12]),
        #: ★ v0.66.7：**每张表自己的匹配档位**；``-1`` = 跟随全局默认。
        #: 缺列的旧库由 ``_migrate`` 补 ``-1`` ⇒ 升级后行为不变。
        "match_level": int(row[13]) if row[13] is not None else -1,
        #: ★ v0.71.0：这张文字词表是否参与图片文字本地 OCR（默认 0）。
        "ocr_image_text": bool(row[14]),
        "targets": list(targets),
        "entry_count": int(entry_count),
        "detector_type": str(row[15] or DETECTOR_KEYWORD),
    }


# ---------------------------------------------------------------------------
# 迁移（同步；由 infra/storage.py 的 _migrate 调用）
# ---------------------------------------------------------------------------


def migrate_wordlists_v2(conn: Any) -> dict:
    """一次性：把旧 ``word_lists`` 搬进新三表 + 建内置表 + 通用兜底。**幂等**。

    返回一份如实的结果字典（供启动自检读取）：
    ``{"migrated": bool, "builtin_lists": int, "entries": int, "skipped": int,
       "per_group_lists": int, "details": [str, ...]}``。

    ⚠️ **失败不影响启动**：捕获所有异常只记 warning（旧表原样保留，回退无碍）。
    """
    report: dict[str, Any] = {
        "migrated": False,
        "builtin_lists": 0,
        "entries": 0,
        "skipped": 0,
        "per_group_lists": 0,
        "details": [],
    }
    try:
        marker = conn.execute(
            "SELECT 1 FROM kv WHERE key = ?", (KV_WORDLISTS_V2_MIGRATED,)
        ).fetchone()
        if marker is not None:
            return report  # 已经搬过：什么都不做（幂等）

        now = time.time()
        id_by_name: dict[str, int] = {}

        # 1) 三份内置词表（builtin=1；黑名单/敏感词 global_scope=1，危险词 =0）。
        for (
            kind, name, recall, notify, mute, secs, sev, gscope
        ) in BUILTIN_LISTS:
            conn.execute(
                "INSERT OR IGNORE INTO word_list_defs (name, enabled, recall,"
                " notify, mute, mute_seconds, severity, global_scope,"
                " builtin, created_at, updated_at) VALUES (?,1,?,?,?,?,?,?,1,?,?)",
                (name, recall, notify, mute, secs, sev, gscope, now, now),
            )
            row = conn.execute(
                "SELECT id FROM word_list_defs WHERE name = ?", (name,)
            ).fetchone()
            id_by_name[name] = int(row[0])
            report["builtin_lists"] += 1

        # 2) 旧词条按 kind 搬进对应内置表；同时记下每个 kind 用到的 scope。
        scopes_by_list: dict[int, set[str]] = {}
        for kind, word, scope, enabled, source in conn.execute(
            "SELECT kind, word, scope, enabled, source FROM word_lists"
        ).fetchall():
            name = _BUILTIN_NAME_BY_KIND.get(str(kind))
            if name is None:
                # 未知 kind（手改过库 / 未来版本）—— 跳过并如实计数，不静默
                report["skipped"] += 1
                continue
            list_id = id_by_name[name]
            conn.execute(
                "INSERT OR IGNORE INTO word_list_entries"
                " (list_id, word, enabled, source, created_at) VALUES (?,?,?,?,?)",
                (list_id, str(word), int(enabled or 0),
                 str(source or "") or ENTRY_SOURCE_MIGRATED, now),
            )
            report["entries"] += 1
            scopes_by_list.setdefault(list_id, set()).add(str(scope or SCOPE_GLOBAL))

        # 3) 旧词条 scope → global_scope / targets（**只对黑名单 / 敏感词**）。
        #    任一 ``scope='*'`` ⇒ 该表全局（同时仍写逐群 target，见下）；只出现
        #    ``scope=<群>`` ⇒ 非全局 + 每条一条 target。
        #    （设计 §9：迁移后逐词分群不再支持，粒度收敛为"整份表"—— 若一个 kind
        #      同时有全局与逐群词，按"全局覆盖所有群"处理，逐群 target 仍写上。）
        #    ⚠️ 危险词的生效范围**不走这里** —— 它由旧的 ``danger_words_enable`` 决定
        #      （见第 4 步）：旧默认是 False，若按 scope 取全局会让没开总闸的群升级后
        #      突然开拦（静默放大处置范围）。
        for kind in (WORD_KIND_BLACKLIST, WORD_KIND_SENSITIVE):
            list_id = id_by_name[_BUILTIN_NAME_BY_KIND[kind]]
            scopes = scopes_by_list.get(list_id, set())
            group_scopes = sorted(s for s in scopes if s and s != SCOPE_GLOBAL)
            # 没有旧词条（scopes 为空）时保持内置默认（全局）；有 ``'*'`` 也全局。
            is_global = (SCOPE_GLOBAL in scopes) or not scopes
            conn.execute(
                "UPDATE word_list_defs SET global_scope = ?, updated_at = ? WHERE id = ?",
                (1 if is_global else 0, now, list_id),
            )
            for scope in group_scopes:
                conn.execute(
                    "INSERT OR IGNORE INTO word_list_targets (list_id, group_ref)"
                    " VALUES (?,?)",
                    (list_id, scope),
                )

        # 保留旧危险词和黑名单直接撤回的分群范围。
        report["per_group_lists"] = _apply_overrides(conn, now, report, id_by_name)

        # 5) 幂等标记（存在即算"已迁移"）。
        conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, '1')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (KV_WORDLISTS_V2_MIGRATED,),
        )
        conn.commit()
        report["migrated"] = True
        _log.info(
            "[N-Guard] 词表迁移完成：内置 %d 份、词条 %d 条、跳过 %d 条、按群兜底 %d 份",
            report["builtin_lists"],
            report["entries"],
            report["skipped"],
            report["per_group_lists"],
        )
        for line in report["details"]:
            _log.info("[N-Guard] 词表迁移明细：%s", line)
    except Exception as exc:
        # 迁移失败**不影响启动**：旧表原样保留，标记不写，下次重试（插入都 OR IGNORE）。
        _log.warning("[N-Guard] 词表迁移失败（旧表保留，不影响启动）：%s", type(exc).__name__)
    return report


def _apply_overrides(
    conn: Any, now: float, report: dict, id_by_name: Mapping[str, int]
) -> int:
    """设计 §4.2 规则 2 的通用兜底。判据只有一个：**行为不变**。

    * **危险词**：生效范围由旧的 ``danger_words_enable``（默认 **False**）决定 ——
      只有**显式开过**的群进 ``targets``；没开的群升级前后都不拦。
      开过的群再按 ``(recall, mute, mute_seconds)`` 取值**分组**：
      - 取 :data:`_DANGER_BASELINE` 值的群并入**内置「危险词」表**；
      - 其它取值**同值合并**成一份独立表（**不逐群建表**，否则词表页会变成一堆近似同名的表）。
    * 旧版启用直接撤回的群保留原来的独立表和作用范围。

    ⚠️ **基准一律取旧 ``EffectivePolicy`` 默认值**，不是新内置表的配置 ——
    否则"没有群开过 danger"的机器会让全局危险词表对所有群生效（静默放大）。
    """
    rows = conn.execute(
        "SELECT group_ref, field, value FROM group_policies"
        f" WHERE field IN ({','.join('?' * len(_MIGRATION_FIELDS))})",
        _MIGRATION_FIELDS,
    ).fetchall()
    by_group: dict[str, dict[str, str]] = {}
    for group_ref, field, value in rows:
        by_group.setdefault(str(group_ref), {})[str(field)] = str(value)

    created = 0

    # -- 危险词：先清空内置表的 targets（幂等重跑/手工库可能残留），再按总闸重填 --
    danger_id = id_by_name["危险词"]
    conn.execute("DELETE FROM word_list_targets WHERE list_id = ?", (danger_id,))
    conn.execute(
        "UPDATE word_list_defs SET global_scope = 0, updated_at = ? WHERE id = ?",
        (now, danger_id),
    )
    value_groups: dict[tuple, list[str]] = {}
    for group_ref, values in by_group.items():
        if not _truthy(values.get(F_DANGER_WORDS_ENABLE), False):
            continue
        sig = (
            _truthy(values.get(F_DANGER_DIRECT_RECALL), _DANGER_BASELINE[0]),
            _truthy(values.get(F_DANGER_DIRECT_MUTE), _DANGER_BASELINE[1]),
            _to_int(values.get(F_DANGER_MUTE_SECONDS), _DANGER_BASELINE[2]),
        )
        value_groups.setdefault(sig, []).append(group_ref)

    baseline_groups = value_groups.pop(_DANGER_BASELINE, [])
    for group_ref in baseline_groups:
        conn.execute(
            "INSERT OR IGNORE INTO word_list_targets (list_id, group_ref) VALUES (?,?)",
            (danger_id, group_ref),
        )
    if baseline_groups:
        report["details"].append(
            f"危险词：{_fmt_groups(baseline_groups)} 开过总闸且取默认后果"
            f"（撤{int(_DANGER_BASELINE[0])}/禁{int(_DANGER_BASELINE[1])}/"
            f"{_DANGER_BASELINE[2]}s）⇒ 并入内置「危险词」表（仅这些群生效）"
        )
    for sig, groups in sorted(value_groups.items()):
        name = _danger_list_name(groups, sig)
        _ensure_list(
            conn, name, groups, now,
            enabled=True, recall=sig[0], notify=False,
            mute=sig[1], mute_seconds=sig[2], severity=10,
        )
        created += 1
        report["details"].append(
            f"危险词：{_fmt_groups(groups)} 取非默认后果"
            f"（撤{int(sig[0])}/禁{int(sig[1])}/{int(sig[2])}s）⇒ 另建「{name}」"
        )
    if not baseline_groups and not value_groups:
        report["details"].append("危险词：没有任何群开过 danger_words_enable ⇒ 内置表 targets 为空（不生效）")

    # 旧版独立配置过直接撤回的群仍使用各自的表。
    forced = sorted(
        g for g, v in by_group.items()
        if _truthy(v.get(F_BLACKLIST_DIRECT_RECALL), False)
    )
    if forced:
        name = _force_blacklist_name(forced)
        _ensure_list(
            conn, name, forced, now,
            enabled=True, recall=True, notify=True,
            mute=False, mute_seconds=600, severity=10,
        )
        created += 1
        report["details"].append(
            f"黑名单直接撤回：{_fmt_groups(forced)} 置 1 ⇒ 另建「{name}」"
        )

    # -- 旧分群词表通道开关被关掉的群：如实报告行为变化（§11 已接受的能力回退）--
    for flag, label in (
        (F_BLACKLIST_WORDS_ENABLE, "黑名单词表"),
        (F_SENSITIVE_WORDS_ENABLE, "敏感词表"),
    ):
        off = sorted(g for g, v in by_group.items() if not _truthy(v.get(flag), True))
        if off:
            report["details"].append(
                f"⚠️ {_fmt_groups(off)} 曾把 {flag}=0（关闭{label}）——"
                f"新模型不支持「排除这些群」，这些群升级后该词表会生效"
                f"（已接受的能力回退，§11）"
            )
    return created


def _fmt_groups(groups: list[str]) -> str:
    return "、".join(g[:12] for g in groups)


def _danger_list_name(groups: list[str], sig: tuple) -> str:
    """危险词"非默认后果"表的名字。**名字必须唯一**（``word_list_defs.name`` UNIQUE）——
    同值群会先被合并，所以按"群集合 + 取值"取名即可避免撞名。"""
    if len(groups) == 1:
        return f"危险词（仅群 {groups[0][:12]}）"
    return f"危险词（{len(groups)} 群：撤{int(sig[0])}/禁{int(sig[1])}/{int(sig[2])}s）"


def _force_blacklist_name(groups: list[str]) -> str:
    if len(groups) == 1:
        return f"黑名单（强制·仅群 {groups[0][:12]}）"
    return f"黑名单（强制·{len(groups)} 群）"


def _ensure_list(
    conn: Any,
    name: str,
    groups: list[str],
    now: float,
    *,
    enabled: bool,
    recall: bool,
    notify: bool,
    mute: bool,
    mute_seconds: int,
    severity: int,
) -> None:
    """建（或以名字复用）一份 ``global_scope=0`` 的词表，并把 ``groups`` 写进 targets。"""
    conn.execute(
        "INSERT OR IGNORE INTO word_list_defs (name, enabled, recall, notify,"
        " mute, mute_seconds, severity, global_scope, builtin,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,0,1,?,?)",
        (
            name, int(enabled), int(recall), int(notify), int(mute),
            int(mute_seconds), int(severity), now, now,
        ),
    )
    row = conn.execute(
        "SELECT id FROM word_list_defs WHERE name = ?", (name,)
    ).fetchone()
    list_id = int(row[0])
    conn.executemany(
        "INSERT OR IGNORE INTO word_list_targets (list_id, group_ref) VALUES (?,?)",
        [(list_id, g) for g in groups],
    )


__all__ = [
    "BUILTIN_LISTS",
    "ENTRY_SOURCE_MIGRATED",
    "KV_WORDLISTS_V2_MIGRATED",
    "MAX_ENTRY_LIMIT",
    "WordListDefMixin",
    "migrate_wordlists_v2",
]
