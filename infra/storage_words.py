"""词表（黑名单 / 敏感词）的持久化 —— ``word_lists`` 表。

从 ``infra/storage.py`` 拆出（那支又超了行数上限）。

**这次拆分不是临时起意**：主干行数预算（⚠️ 判据目前不存在，属于约定）要求
``OVER_DEFAULT_NOTES`` 里早就写着补偿动作 ——
「剩余的词表块若再增长，应照此继续拆到 ``storage_words.py``」。
现在词表块因为多了「分页浏览 / 搜索 / 批量导入」而增长，按账本执行。

数据域的边界很清楚：**词表**是一张独立的表、独立的版本号
（``KV_WORDLIST_VERSION``），与违规记录、图片哈希、分群策略互不相干。

⚠️ 分页浏览（:meth:`WordListMixin.list_words_page`）是**必须**的：
敏感词表可能几十万条，一次全量返回会把浏览器和事件循环一起拖死。
分页与搜索都交给 SQL（``LIMIT/OFFSET`` + ``LIKE``），不在 Python 里切。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable, Mapping

from core.log import get_logger
from infra.storage_hashes import SCOPE_GLOBAL

_log = get_logger()

#: 词表种类。
#:
#: ⚠️ 新增一种 kind 时**必须**同时改这里、``infra/storage.py`` 的再导出、以及
#: ``features/webui_views.py`` 与 ``pages/console/app.js`` 里那些**曾经写死**
#: 种类列表的地方 —— 少了任何一处，那个词表在面板上就是"看不见/改不了"的空壳。
#: 存储层的判据是 ``if kind not in WORD_KINDS``（**静默返回空**），
#: 所以拼错一个字母的表现是"配了词一点用也没有"，不报任何错。
WORD_KIND_BLACKLIST = "blacklist"
WORD_KIND_SENSITIVE = "sensitive"
#: 危险词表（v0.63.0 新增）：命中即**直接处置**（撤回 + 禁言，分群开关，见 core/keys.py）。
#: 与黑名单词表**分开存**是刻意的 —— 一次手误不该把所有词的惩罚都升级成禁言。
WORD_KIND_DANGEROUS = "danger"
WORD_KINDS: tuple[str, ...] = (WORD_KIND_BLACKLIST, WORD_KIND_SENSITIVE, WORD_KIND_DANGEROUS)

#: 词表版本键（供内存自动机判断是否需要重建）。
KV_WORDLIST_VERSION = "wordlist_version"


class WordListMixin:
    """``word_lists`` 表的读写。宿主 ``SqliteStore`` 提供 ``_conn`` / ``_lock``。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _read_kv_int(self, key: str) -> int:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def replace_words(
        self, kind: str, words: Any, *, scope: str = SCOPE_GLOBAL, source: str = "manual"
    ) -> int:
        """**整体替换**某 (kind, scope) 下的词表，返回写入条数。

        用批量替换而不是逐条追加，是为了支持"从文件导入一份新词表"这个场景 ——
        逐条插入十万次会慢到不可用，这里用一个事务一次写完。
        """
        if not self.ready:
            return 0
        if kind not in WORD_KINDS:
            return 0
        cleaned = _clean_words(words)
        try:
            return await asyncio.to_thread(
                self._replace_words, kind, cleaned, str(scope or SCOPE_GLOBAL), str(source)[:64]
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入词表失败：%s", exc)
            return 0

    def _replace_words(self, kind: str, words: list[str], scope: str, source: str) -> int:
        assert self._conn is not None
        now = time.time()
        with self._lock:
            self._conn.execute(
                "DELETE FROM word_lists WHERE kind=? AND scope=?", (kind, scope)
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO word_lists"
                " (kind, word, scope, enabled, source, created_at) VALUES (?,?,?,1,?,?)",
                [(kind, word, scope, source, now) for word in words],
            )
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return len(words)

    async def add_word(
        self, kind: str, word: str, *, scope: str = SCOPE_GLOBAL, source: str = "manual"
    ) -> bool:
        if not self.ready or kind not in WORD_KINDS:
            return False
        token = str(word or "").strip()
        if not token:
            return False
        try:
            await asyncio.to_thread(
                self._add_word, kind, token, str(scope or SCOPE_GLOBAL), str(source)[:64]
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入词条失败：%s", exc)
            return False
        return True

    def _add_word(self, kind: str, word: str, scope: str, source: str) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO word_lists"
                " (kind, word, scope, enabled, source, created_at) VALUES (?,?,?,1,?,?)",
                (kind, word, scope, source, time.time()),
            )
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()

    async def remove_word(self, kind: str, word: str, *, scope: str = SCOPE_GLOBAL) -> int:
        if not self.ready or kind not in WORD_KINDS:
            return 0
        token = str(word or "").strip()
        if not token:
            return 0
        try:
            return await asyncio.to_thread(
                self._remove_word, kind, token, str(scope or SCOPE_GLOBAL)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 删除词条失败：%s", exc)
            return 0

    def _remove_word(self, kind: str, word: str, scope: str) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM word_lists WHERE kind=? AND word=? AND scope=?",
                (kind, word, scope),
            )
            if cursor.rowcount:
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
            return int(cursor.rowcount or 0)

    async def list_words(self, kind: str, *, scope: str = SCOPE_GLOBAL) -> list[str]:
        if not self.ready or kind not in WORD_KINDS:
            return []
        try:
            return await asyncio.to_thread(self._list_words, kind, str(scope or SCOPE_GLOBAL))
        except Exception as exc:
            _log.warning("[N-Guard] 列出词表失败：%s", exc)
            return []

    def _list_words(self, kind: str, scope: str) -> list[str]:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "SELECT word FROM word_lists WHERE kind=? AND scope=? AND enabled=1"
                " ORDER BY created_at",
                (kind, scope),
            )
            rows = cursor.fetchall()
        return [str(row[0]) for row in rows]

    async def list_words_page(
        self,
        kind: str,
        *,
        scope: str = SCOPE_GLOBAL,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
    ) -> tuple[list[str], int]:
        """**分页 + 搜索**列出词条。返回 ``(词条, 命中总数)``。

        为什么必须分页：敏感词表可能几十万条（用户明说过要导大表）。
        `list_words()` 是全量返回 —— 那是给内存自动机建索引用的，
        **绝不能拿去喂浏览器**：一次几十万条会把页面和事件循环一起拖死。

        分页与搜索都交给 SQL 做（``LIMIT/OFFSET`` + ``LIKE``），
        不在 Python 里切 —— Python 里切意味着还是把所有行读了出来。
        """
        if not self.ready or kind not in WORD_KINDS:
            return [], 0
        try:
            return await asyncio.to_thread(
                self._list_words_page,
                kind,
                str(scope or SCOPE_GLOBAL),
                max(0, int(offset)),
                max(1, min(500, int(limit))),
                str(query or "").strip(),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 分页列出词表失败：%s", exc)
            return [], 0

    def _list_words_page(
        self, kind: str, scope: str, offset: int, limit: int, query: str
    ) -> tuple[list[str], int]:
        assert self._conn is not None
        where = "kind=? AND scope=? AND enabled=1"
        params: list[Any] = [kind, scope]
        if query:
            # 转义 LIKE 的通配符 —— 否则用户搜 "%" 会把整表捞出来
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND word LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM word_lists WHERE {where}", params
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"SELECT word FROM word_lists WHERE {where} ORDER BY word LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return [str(row[0]) for row in rows], total

    async def add_words(
        self, kind: str, words: Any, *, scope: str = SCOPE_GLOBAL, source: str = "import"
    ) -> int:
        """**批量追加**词条（一次事务）。返回实际写入条数。

        与 :meth:`replace_words` 的区别：那个是**整表替换**（用于"这张表就是全部"），
        这个是**追加**（用于"再导入一批"）。导入大表时逐条 add_word 会慢到不可用。
        """
        cleaned = _clean_words(words)
        if not self.ready or kind not in WORD_KINDS or not cleaned:
            return 0
        try:
            return await asyncio.to_thread(
                self._add_words, kind, cleaned, str(scope or SCOPE_GLOBAL), str(source)[:64]
            )
        except Exception as exc:
            _log.warning("[N-Guard] 批量写入词条失败：%s", exc)
            return 0

    def _add_words(self, kind: str, words: list[str], scope: str, source: str) -> int:
        assert self._conn is not None
        now = time.time()
        with self._lock:
            before = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_lists WHERE kind=? AND scope=?", (kind, scope)
                ).fetchone()[0]
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO word_lists"
                " (kind, word, scope, enabled, source, created_at) VALUES (?,?,?,1,?,?)",
                [(kind, word, scope, source, now) for word in words],
            )
            after = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM word_lists WHERE kind=? AND scope=?", (kind, scope)
                ).fetchone()[0]
            )
            changed = max(0, after - before)
            if changed:
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return changed

    async def count_words(self, kind: str) -> Mapping[str, int]:
        """按作用域统计词条数（供诊断）。"""
        result: dict[str, int] = {}
        if not self.ready or kind not in WORD_KINDS:
            return result
        try:
            result = await asyncio.to_thread(self._count_words, kind)
        except Exception as exc:
            _log.warning("[N-Guard] 统计词表失败：%s", exc)
        return result

    def _count_words(self, kind: str) -> dict[str, int]:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "SELECT scope, COUNT(*) FROM word_lists WHERE kind=? GROUP BY scope", (kind,)
            )
            rows = cursor.fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    async def wordlist_version(self) -> int:
        """词表版本号。任何一次写入都会让它变化，供内存自动机判断是否重建。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._read_kv_int, KV_WORDLIST_VERSION)
        except Exception:
            return 0


def _clean_words(words: Any) -> list[str]:
    """把任意输入归一成**去重、去空、保序**的词表。

    支持：换行分隔的字符串 / 任意可迭代对象 / 单个字符串。
    同时剥离首尾空白与常见引号，并丢掉空串 ——
    空模式串会匹配任意位置，是明确的 bug 来源，必须挡在这一层。
    """
    if words is None:
        return []
    if isinstance(words, str):
        raw: Iterable[Any] = words.splitlines()
    elif isinstance(words, (list, tuple, set, frozenset)):
        raw = words
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        token = str(item or "").strip().strip("\"'").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out
