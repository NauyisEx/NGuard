"""图片哈希黑名单的持久化（``image_blacklist`` 表）。

与 ``infra/storage_policies.py`` 同属一次拆分：``infra/storage.py`` 超出
行数预算时，按"**数据域**"把它拆开，而不是抬预算。

这里是**运营资产**（管理员手动拉黑的表情包集合），因此必须落盘 ——
重启丢掉黑名单会让"昨天拉黑的图今天又能发了"。

作用域语义：全局（``*``）与分群**叠加**，只增拦截。
某群解黑不会影响其它群，也不会影响全局 —— 避免"一处解黑、全网失效"。
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from core.log import get_logger
from infra import perceptual
from infra.imagecache import DEFAULT_MIN_PREFIX

_log = get_logger()

#: 黑名单作用域：全局。分群作用域直接填 ``group_ref``。
SCOPE_GLOBAL = "*"

#: 备注的**字符上限**。存储层是最终落盘方，所以上限定义在这里；
#: ``features/webui_image_actions.py`` 引用同一个常量给用户可读的 400。
#: 单向依赖成立：infra 不反向依赖 features。
MAX_NOTE_CHARS = 200

#: 来源群标识的**字符上限**。群标识正常是 32 位左右的 openid；这里给足余量，
#: 同时防止某个自定义 context 塞进超长串把行撑大。**超长直接截断**（不同 note：
#: 备注超长是拒写，因为备注是用户可见文本；来源群只是个标识，截断不改变语义）。
MAX_SOURCE_REF_CHARS = 128

# 前缀的**绝对最短长度**是 ``DEFAULT_MIN_PREFIX``（从 ``infra.imagecache`` 引入，
# 全项目只此一个 8）。分工与理由：**可配**的那层
# （``advanced.image_blacklist_min_prefix``）留在服务与 handler —— 它们拿得到
# settings；存储层拿不到 settings，所以这里把 ``DEFAULT_MIN_PREFIX`` 当作
# **不可配的硬下限**。为什么必须有这层兜底：``remove_image_hash`` 会被
# service/handler 之外的直接调用触达（未来代码、脚本、单测），一旦没人复核
# 前缀长度，一个 4 位前缀就能一次误删约 3% 的黑名单（按表上限 2000 条估）。
# 8 位十六进制 = 32 bit，误删概率约 4.7e-07，是可接受的下限。
#
# 编码也要过关：删除用的是 ``hash LIKE '<前缀>%'``，若前缀里混入 SQL 的
# LIKE 通配符 ``%`` / ``_``，一个 8 字符的 ``"________"`` 就能把整个作用域
# 清空 —— 比"前缀太短"严重得多。所以只接受十六进制字符，其余一律返回 0。
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]+$")


class ImageHashMixin:
    """``image_blacklist`` 表的读写。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def add_image_hash(
        self,
        image_hash: str,
        *,
        scope: str = SCOPE_GLOBAL,
        note: str = "",
        phash: str = "",
        source_ref: str = "",
    ) -> bool:
        """写入一条黑名单。**返回是否真的写进去了**（禁止假成功）。

        ``phash`` 是感知指纹（见 ``infra/perceptual.py``），可为空 ——
        空表示"这条只有精确哈希可用"，这不是错误，而是**如实降级**：
        老库升级上来的条目、引用拉黑拿不到字节的条目都走这条路。

        ``source_ref`` = "**拉黑动作发生的那个群**"（2026-10-13 新增，供面板显示
        "这条来自哪个群"）。取值语义：

        * 群内命令拉黑 ⇒ 传当前群标识（即使命令是「全局」，来源仍是那个群）；
        * 面板全局操作 / 历史数据 / 拿不到群上下文 ⇒ 传 ``""``（= 不知道）。

        ⚠️ **它不是 ``scope``** —— 两者回答不同的问题：
        ``scope`` 是"这条黑名单**在哪些群生效**"（全局 ``*`` 或某个群），
        ``source_ref`` 是"它**是从哪个群来的**"。别混用。
        """
        if not self.ready:
            return False
        digest = str(image_hash or "").strip().lower()
        if not digest:
            return False
        text = str(note or "")
        if len(text) > MAX_NOTE_CHARS:
            # 超长备注**拒绝写入**，而不是悄悄 ``[:MAX_NOTE_CHARS]`` 截断。
            # 理由：项目纪律是「禁止静默失效」—— 静默截断会让调用方
            # （未来代码 / 直接服务调用）以为整条备注都存下了，实际数据已被改写。
            # 同时「存储层不把异常抛给领域层」是硬约定 —— 两者之间的取舍是：
            # 返回 ``False``（如实说「没写进去」），让调用方自己决定怎么处理，
            # 既不静默改数据，也不用异常穿透层边界。
            _log.warning(
                "[N-Guard] 拒绝写入超长备注的图片黑名单条目（%d > %d 字）",
                len(text),
                MAX_NOTE_CHARS,
            )
            return False
        try:
            await asyncio.to_thread(
                self._add_hash,
                digest,
                str(scope or SCOPE_GLOBAL),
                text,
                str(phash or ""),
                str(source_ref or "")[:MAX_SOURCE_REF_CHARS],
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入图片黑名单失败：%s", exc)
            return False
        return True

    def _add_hash(
        self, digest: str, scope: str, note: str, phash: str, source_ref: str = ""
    ) -> None:
        # ⚠️ ``phash`` 用 CASE 而不是直接覆盖：同一条 (hash, scope) 被重新写入时，
        # 如果这次**没带**感知指纹（例如引用拉黑拿不到字节），不能把库里已有的
        # 指纹抹成空 —— 那会让"本来能跨转码命中"的条目**倒退成只能精确命中**，
        # 而且完全没有痕迹。
        # ``source_ref`` 同理用 CASE：同一条被重新写入时若**没带来源群**
        # （面板全局操作 / 无群上下文的调用点），不能把已有来源抹成空。
        with self._lock:
            self._conn.execute(
                "INSERT INTO image_blacklist"
                " (hash, scope, created_at, note, phash, source_ref)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(hash, scope) DO UPDATE SET"
                "   created_at = excluded.created_at,"
                "   note = excluded.note,"
                "   phash = CASE WHEN excluded.phash <> ''"
                "                THEN excluded.phash ELSE image_blacklist.phash END,"
                "   source_ref = CASE WHEN excluded.source_ref <> ''"
                "                     THEN excluded.source_ref"
                "                     ELSE image_blacklist.source_ref END",
                (digest, scope, time.time(), note, phash, source_ref),
            )
            self._conn.commit()

    async def remove_image_hash(self, prefix: str, *, scope: str = SCOPE_GLOBAL) -> int:
        """按**前缀**解除。

        这里**必须**自己再判一次最短前缀，而不是信任上层：service/handler
        之外的直接调用会绕过它们的正则。非法（过短）前缀返回 ``0`` ——
        如实说「一条都没删」，**不抛异常**（存储层不把异常抛给领域层）。
        """
        if not self.ready:
            return 0
        token = str(prefix or "").strip().lower()
        if len(token) < DEFAULT_MIN_PREFIX or not _HEX_PREFIX_RE.match(token):
            # 过短的前缀会一次误删一大片；非十六进制（含 LIKE 通配符 %/_）
            # 能整片清空 —— 两者都是灾难而非功能，挡在这里。
            _log.warning(
                "[N-Guard] 拒绝用非法前缀解除图片黑名单（需 %d+ 位十六进制）",
                DEFAULT_MIN_PREFIX,
            )
            return 0
        try:
            return await asyncio.to_thread(
                self._remove_hash, token, str(scope or SCOPE_GLOBAL)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 解除图片黑名单失败：%s", exc)
            return 0

    def _remove_hash(self, prefix: str, scope: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM image_blacklist WHERE scope=? AND hash LIKE ?",
                (scope, f"{prefix}%"),
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed

    async def match_image_hash(
        self,
        image_hash: str,
        *,
        group_ref: str = "",
        min_prefix: int = DEFAULT_MIN_PREFIX,
        phash: str = "",
        max_distance: int = 0,
    ) -> dict[str, Any] | None:
        """判断某张图是否被拉黑；命中返回 ``{"hash":…, "via":…, "distance":…}``。

        **两轨，先精确后相似**：

        1. **精确轨**：黑名单条目是**前缀**，图片哈希以其开头即算命中。
           这样管理员可以用短前缀批量解除同类图片；而前缀长度的下限
           （``min_prefix``）防止"填一个字符就命中一大片"。
        2. **相似轨**（``phash`` 与 ``max_distance`` 都有效时才有意义）：
           比对 :mod:`infra.perceptual` 的感知指纹，汉明距离 ≤ ``max_distance``
           即算命中。**这是"同一张图被平台重新编码 / 换账号上传"唯一的命中途径** ——
           那些情况下字节不同，sha256 永远对不上。

        为什么先精确再相似：精确命中是**无歧义**的（同一个字节序列），
        相似命中带阈值、有误判面。先做零风险的那一层，
        既省掉相似轨的计算，也让日志里的命中原因一目了然。
        """
        if not self.ready:
            return None
        digest = str(image_hash or "").strip().lower()
        if not digest and not phash:
            return None
        try:
            entries = await asyncio.to_thread(self._list_hashes, str(group_ref or ""))
        except Exception as exc:
            _log.warning("[N-Guard] 查询图片黑名单失败：%s", exc)
            return None

        floor = max(1, int(min_prefix))
        for entry in entries:
            candidate = entry["hash"]
            if len(candidate) < floor:
                # 过短的条目视为无效，避免它把整片哈希都拦下来
                continue
            if digest and digest.startswith(candidate):
                return {"hash": candidate, "via": "exact", "distance": 0}

        limit = int(max_distance or 0)
        probe = str(phash or "").strip().lower()
        if not probe or limit <= 0:
            return None

        best: dict[str, Any] | None = None
        best_distance = limit + 1
        for entry in entries:
            stored = str(entry.get("phash") or "")
            if not stored:
                # 这条没有感知指纹（老库升级上来的、或写入时拿不到字节）→
                # 它就是"只能精确匹配"，**不能**拿它去比相似度。
                continue
            distance = perceptual.distance(stored, probe)
            if distance <= limit and distance < best_distance:
                best_distance = distance
                best = {"hash": entry["hash"], "via": "phash", "distance": distance}
        return best

    async def list_image_hashes(self, *, group_ref: str = "") -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._list_hashes, str(group_ref or ""))
        except Exception as exc:
            _log.warning("[N-Guard] 列出图片黑名单失败：%s", exc)
            return []

    def _list_hashes(self, group_ref: str) -> list[dict[str, Any]]:
        # ⚠️ 这里是**唯一**从 ``image_blacklist`` 取行的 SELECT。新增列必须同步带上
        # （本项目踩过"列表接口带、导出接口不带"的坑）—— 面板的"来自哪个群"就靠它。
        sql = (
            "SELECT hash, scope, created_at, note, phash, source_ref FROM image_blacklist"
        )
        params: tuple = ()
        if group_ref:
            sql += " WHERE scope IN (?, ?)"
            params = (SCOPE_GLOBAL, group_ref)
        sql += " ORDER BY created_at DESC LIMIT 2000"
        with self._lock:
            cursor = self._conn.execute(sql, params)
            rows = cursor.fetchall()
        return [
            {
                "hash": row[0],
                "scope": row[1],
                "created_at": row[2],
                "note": row[3],
                "phash": row[4],
                #: 来源群（'' = 不知道 / 历史数据 / 面板全局操作）。**不是 scope**。
                "source_ref": row[5],
            }
            for row in rows
        ]


__all__ = ["SCOPE_GLOBAL", "ImageHashMixin"]
