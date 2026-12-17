"""图片哈希黑名单 —— 「拉黑某张表情包」的落地。

工作方式
--------
对每张图算两个指纹，**两轨匹配**：

1. ``sha256(bytes)`` —— 与黑名单条目做**前缀匹配**，命中即判违规、直接撤回；
2. **感知指纹（pHash）** —— 汉明距离 ≤ 阈值即命中（可关，见下）。

它**不需要视觉模型**，因此可以在还没接图片语义审查时独立上线 ——
这是最实用的一块：运营遇到讨厌的表情包，拉黑一次，以后每次出现都自动处理。

为什么必须加第二轨（2026-10-04 真机事故）
-----------------------------------------
QQ 会**重新编码**图片：同一张图换账号上传，平台给出的是**不同字节**
（实测三个账号得到三个不同 sha256）。于是只比 sha256 的结局是
「我拉黑了，但别人发还是能发」—— 这恰恰是用户最想要的能力失效。
感知指纹不要求字节一致，只要求"看起来是同一张"。

代价与边界（如实告知）
----------------------
* 相似轨**有误判面**，所以有独立开关、可调阈值，且**低信息量图**
  （纯色块、大片纯色 + 矩形）会被自动退回精确轨并留痕 —— 那些图的
  感知指纹本质上不可靠，见 ``infra/perceptual.py`` 的实测说明；
* **裁边 / 二次构图不在覆盖范围内**（画面平移会让中频系数成片变号）；
* 关掉开关后行为与改造前**逐字一致**（只比精确前缀）。

为什么用前缀匹配而不是全等（精确轨）
------------------------------------
同一张表情包经常有多个变体（平台转码、不同清晰度），全等匹配会漏。
前缀匹配让运营可以用一段短前缀覆盖一族图片。

但前缀必须设**长度下限**（``min_hash_prefix``）：填一个字符就命中一大片，
那是灾难而不是功能。

作用域
------
全局（``*``）与分群**叠加**、只增拦截。某群解黑不会影响其它群，也不会影响全局。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from infra import perceptual

_log = get_logger()

SCOPE_GLOBAL = "*"
DEFAULT_MIN_PREFIX = 8


def normalize_hash(value: Any) -> str:
    """归一扫来的哈希：小写、去空白、只保留十六进制字符。

    复制粘贴时经常带上空格或引号，直接存会变成一条永远匹配不上的死条目。
    """
    if not isinstance(value, str):
        return ""
    token = value.strip().lower().strip("\"'")
    return "".join(ch for ch in token if ch in "0123456789abcdef")


def _normalize_phash(value: Any) -> str:
    """归一化**感知**指纹：只接受**长度完全正确**的形态，否则返回空串。

    与 :func:`normalize_hash` 的宽容不同，这里必须严格：前缀匹配对短串是安全的
    （短前缀 = 更宽的命中），而感知指纹对短串是**错的**——位数不同就无法比汉明距离。
    """
    token = str(value or "").strip().lower().strip("\"'")
    return token if perceptual.is_valid(token) else ""


class ImageBlacklist:
    """图片哈希黑名单。包一层存储，集中处理前缀下限与规范化。"""

    def __init__(self, store: Any = None, *, min_prefix: int = DEFAULT_MIN_PREFIX) -> None:
        self._store = store
        self._min_prefix = max(1, int(min_prefix))

    @property
    def min_prefix(self) -> int:
        return self._min_prefix

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    async def match(
        self,
        image_hash: str,
        *,
        group_ref: str = "",
        phash: str = "",
        max_distance: int = 0,
    ) -> Mapping[str, Any] | None:
        """命中则返回 ``{"hash", "via", "distance"}``；未命中返回 ``None``。**永不抛异常。**

        ``via`` 取值：``"exact"``（sha256 前缀命中）/ ``"phash"``（感知指纹相似命中）。
        ``max_distance`` ≤ 0 或 ``phash`` 为空时只走精确轨 —— 也就是**关闭感知哈希
        后的行为与改造前逐字一致**。
        """
        if self._store is None:
            return None
        digest = normalize_hash(image_hash)
        probe = _normalize_phash(phash)
        if not digest and not probe:
            return None
        try:
            return await self._store.match_image_hash(
                digest,
                group_ref=str(group_ref or ""),
                min_prefix=self._min_prefix,
                phash=probe,
                max_distance=max(0, int(max_distance or 0)),
            )
        except Exception as exc:
            # 查询失败不能变成"放行"的静默理由，但也不能阻断审核
            _log.warning("[N-Guard] 图片黑名单查询失败：%s", type(exc).__name__)
            return None

    async def match_lists(
        self,
        image_hash: str,
        *,
        group_ref: str = "",
        phash: str = "",
        max_distance: int = 0,
        default_severity: int = 0,
        row_budget: int = 0,
    ) -> list[Mapping[str, Any]]:
        """按**分表**匹配：返回**每张命中表一项**（形状可直接喂 ``wordlist_summary``）。

        与 :meth:`match` 的分工：

        * 这个是 v0.68.0 的新路径（多表 + 每表后果 + 每表 pHash 阈值）；
        * 旧的 :meth:`match` **保留原样** —— 面板的"按前缀解除"、迁移回退路径
          仍然走它，删掉会让老库再没有拦截能力。

        ``default_severity`` 只用于**回退项**：旧表里的条目没有"表 severity"
        这个概念，得由调用方把 ``advanced.severity_image_black`` 传进来。
        给 0 会把整条判定的 severity 拉到 0、连阈值都过不了（等于静默放行）。

        **永不抛异常**：查询失败按"没命中"处理并留痕 —— 既不能变成放行的
        静默理由，也不能阻断审核。
        """
        if self._store is None:
            return []
        digest = normalize_hash(image_hash)
        probe = _normalize_phash(phash)
        if not digest and not probe:
            return []

        finder = getattr(self._store, "match_image_lists", None)
        migrated = getattr(self._store, "image_lists_migrated", None)
        if callable(finder) and callable(migrated):
            try:
                if await migrated():
                    kwargs: dict[str, Any] = {
                        "group_ref": str(group_ref or ""),
                        "digest": digest,
                        "phash": probe,
                    }
                    #: ⚠️ **只有 >0 才传**：存储层 `_as_int(0)` 返回 0、再被
                    #: `max(1, ...)` 夹成 1 ⇒ 传个 0 进去等于「只比对一条」，
                    #: 那会让黑名单几乎全体失效，而且完全看不出来。
                    if int(row_budget or 0) > 0:
                        kwargs["row_budget"] = int(row_budget)
                    found = await finder(**kwargs)
                    return [dict(item) for item in (found or ())]
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "[N-Guard] 分表匹配失败（回退旧表）：%s", type(exc).__name__
                )

        #: 没迁移成功（老库 / 迁移异常）⇒ 走旧表，**否则升级那一刻会漏拦**。
        hit = await self.match(
            image_hash, group_ref=group_ref, phash=phash, max_distance=max_distance
        )
        if not hit:
            return []
        return [
            {
                #: `id` 与 `list_id` 都给：新路径的存储层用 `id`，面板/前端历史
                #: 字段名用 `list_id`，回退项要能同时被两边读到。
                "id": 0,
                "list_id": 0,
                "name": "图片黑名单（旧表）",
                "force": False,
                "recall": True,
                "warn": False,
                "notify": False,
                "mute": False,
                "mute_seconds": 0,
                "escalate_llm": False,
                #: 旧条目没有"表 severity"，用调用方给的默认
                #: （规则里就是 `advanced.severity_image_black`）。
                "severity": int(default_severity or 0),
                "global_scope": True,
                "builtin": True,
                #: 旧表没有"表级阈值/开关"这一层：给具体默认值（16 / 开），
                #: 调用方按表判定的代码路径就不必再写一条"老项例外"分支。
                "phash_max_distance": 16,
                "phash_enable": True,
                "via": str(hit.get("via") or ""),
                "distance": int(hit.get("distance") or 0),
                "hash": str(hit.get("hash") or ""),
            }
        ]

    async def split_lists_ready(self) -> bool:
        """是否走**分表**模型（多表 + 每表后果）。

        ★ 判据与 :meth:`match_lists` **必须同源**：两处各判一次、判法不一致，
        就会出现「写进了新表、匹配还在读旧表」⇒ 表现为**拉黑了不生效**，
        而且不报任何错。所以两边都只问存储层那一个 kv 标记。
        """
        if self._store is None:
            return False
        probe = getattr(self._store, "image_lists_migrated", None)
        if not callable(probe):
            return False
        try:
            return bool(await probe())
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "[N-Guard] 读取图片黑名单迁移标记失败：%s", type(exc).__name__
            )
            return False

    async def ensure_group_list(self, group_ref: str) -> int:
        """确保「本群那张默认表」存在并返回 id（0 = 没建成）。**群内命令的唯一落点**。

        懒创建：没拉黑过的群不会有空表。建表 + 写生效群由存储层一次做完
        （只建表不写 targets 的话，这张表**不在任何群生效** —— 写过但从不拦）。
        """
        if self._store is None:
            return 0
        ensure = getattr(self._store, "ensure_group_list", None)
        if not callable(ensure):
            return 0
        try:
            return int(await ensure(str(group_ref or "")) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 创建群内图片黑名单表失败：%s", type(exc).__name__)
            return 0

    async def add_item(
        self,
        list_id: Any,
        image_hash: str,
        *,
        phash: str = "",
        note: str = "",
        source: str = "manual",
        source_ref: str = "",
        max_items: int = 0,
    ) -> tuple[bool, str]:
        """往**某张表**加一条，返回 ``(是否写入, 原因)``。

        与 :meth:`add` 的分工：那个写的是**旧表**（升级前的单表模型，只为回退
        保留），这个写的是分表模型 —— 群内命令与控制台都要走这里。

        原因码 ``duplicate`` / ``full`` / ``bad_hash`` / ``not_ready`` /
        ``no_list`` / ``error`` **必须被调用方转成人话**：只回一个 False，
        「为什么没拉黑」就无从查起（本项目不许把跳过藏在 False 里）。
        """
        if self._store is None:
            return False, "not_ready"
        digest = normalize_hash(image_hash)
        if len(digest) < self._min_prefix:
            _log.warning(
                "[N-Guard] 拒绝写入过短的图片哈希（%d < %d 位）",
                len(digest),
                self._min_prefix,
            )
            return False, "bad_hash"
        probe = _normalize_phash(phash)
        if probe and not perceptual.is_valid(probe):
            #: 形状不对的感知指纹**不写**（写进去也永远匹配不上），但不因此拒掉整条。
            _log.warning("[N-Guard] 感知指纹形状不对，本条只按精确哈希匹配")
            probe = ""
        adder = getattr(self._store, "add_image_item", None)
        if not callable(adder):
            return False, "not_ready"
        try:
            ok, reason = await adder(
                list_id,
                digest,
                phash=probe,
                note=str(note or ""),
                source=str(source or "manual"),
                source_ref=str(source_ref or ""),
                max_items=max(0, int(max_items or 0)),
            )
            return bool(ok), str(reason or "")
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 写入图片黑名单条目失败：%s", type(exc).__name__)
            return False, "error"

    async def list_id_for_scope(self, scope: str) -> int:
        """本群 / 全局那张**内置表**的 id。``0`` = 还没有这张表。

        ★ **只查，不建**：面板上"删除某条"不该顺手给一个从没拉黑过的群
        建一张空表（那是可见的副作用，还会让人以为这个群配过什么）。

        ★ 群表按 **``group_owner``** 查，**不按名字**：名字里带群备注（用户
        可改的文本），备注一改名就变了 ⇒ 按名字查会"找不到表"，表现为
        「解除拉黑的按钮点了没反应」。全局表仍按名字查（它只有一张、且名字恒定）。

        名字常量必须用存储层**同一份**（``GLOBAL_LIST_NAME``）—— 这里再写一遍
        就是两份名单。那个常量在 ``infra/storage_imagelists.py``，而它 import 了
        本模块的 ``DEFAULT_MIN_PREFIX`` ⇒ **必须就地延迟导入**，模块级会成环。
        """
        if self._store is None:
            return 0
        token = str(scope or "").strip()
        if token not in ("", "*"):
            finder = getattr(self._store, "find_group_list", None)
            if not callable(finder):
                return 0
            try:
                found = await finder(token)
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "[N-Guard] 查找群内图片黑名单表失败：%s", type(exc).__name__
                )
                return 0
            return int(found.get("id") or 0) if isinstance(found, Mapping) else 0

        getter = getattr(self._store, "get_image_list", None)
        if not callable(getter):
            return 0
        try:
            from infra.storage_imagelists import GLOBAL_LIST_NAME
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取内置表名失败：%s", type(exc).__name__)
            return 0
        try:
            found = await getter(name=GLOBAL_LIST_NAME)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 查找图片黑名单表失败：%s", type(exc).__name__)
            return 0
        if not isinstance(found, Mapping):
            return 0
        return int(found.get("id") or 0)

    async def create_image_list(
        self, name: str, *, global_scope: bool = True, **fields: Any
    ) -> int:
        """**严格**新建一张自建表（同名一律失败，返回 0）。面板「新建」走这里。

        与 :meth:`ensure_group_list` 的区别：那个是"确保存在"（幂等复用），
        这个是"我要一张新表" —— 同名时必须**明确失败**，否则用户以为建了
        一张空表、实际改的是别人正在用的表。
        """
        if self._store is None:
            return 0
        creator = getattr(self._store, "create_image_list", None)
        if not callable(creator):
            return 0
        try:
            return int(await creator(
                str(name or ""), global_scope=bool(global_scope), **fields
            ) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 新建图片黑名单表失败：%s", type(exc).__name__)
            return 0

    async def remove_items_by_prefix(self, list_id: Any, prefix: str) -> int:
        """在某张表里按前缀删条目，返回删掉的条数。**前缀过短直接拒绝。"""
        if self._store is None:
            return 0
        digest = normalize_hash(prefix)
        if len(digest) < self._min_prefix:
            _log.warning(
                "[N-Guard] 拒绝用过短前缀解除（%d < %d 位）",
                len(digest),
                self._min_prefix,
            )
            return 0
        remover = getattr(self._store, "remove_image_items_by_prefix", None)
        if not callable(remover):
            return 0
        try:
            return int(await remover(list_id, digest) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 解除图片黑名单失败：%s", type(exc).__name__)
            return 0

    async def add(
        self,
        image_hash: str,
        *,
        scope: str = SCOPE_GLOBAL,
        note: str = "",
        phash: str = "",
        source_ref: str = "",
    ) -> bool:
        """把一条哈希加进黑名单。

        ``source_ref`` = "**拉黑动作发生的那个群**"（面板要显示"这条来自哪个群"）。
        它**不是** ``scope``（scope 才是"这条在哪些群生效"）—— 两者是不同的问题。
        这里只做**原样转发**，规范化 / 长度上限都由存储层负责。
        """
        if self._store is None:
            return False
        digest = normalize_hash(image_hash)
        if len(digest) < self._min_prefix:
            # 太短的前缀会误伤一大片，直接拒绝比事后排查好
            _log.warning("[N-Guard] 拒绝写入过短的图片哈希（%d < %d 位）", len(digest), self._min_prefix)
            return False
        probe = _normalize_phash(phash)
        if probe and not perceptual.is_valid(probe):
            # 形状不对的感知指纹**不写**（写进去也永远匹配不上，只会让人以为开了），
            # 但不因此拒掉整条：精确哈希那一轨照常生效，属如实降级。
            _log.warning("[N-Guard] 感知指纹形状不对，本条只按精确哈希匹配")
            probe = ""
        try:
            return bool(
                await self._store.add_image_hash(
                    digest,
                    scope=scope or SCOPE_GLOBAL,
                    note=note,
                    phash=probe,
                    source_ref=source_ref,
                )
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入图片黑名单失败：%s", type(exc).__name__)
            return False

    async def remove(self, prefix: str, *, scope: str = SCOPE_GLOBAL) -> int:
        if self._store is None:
            return 0
        digest = normalize_hash(prefix)
        if len(digest) < self._min_prefix:
            _log.warning("[N-Guard] 拒绝用过短前缀解除（%d < %d 位）", len(digest), self._min_prefix)
            return 0
        try:
            return int(await self._store.remove_image_hash(digest, scope=scope or SCOPE_GLOBAL))
        except Exception as exc:
            _log.warning("[N-Guard] 解除图片黑名单失败：%s", type(exc).__name__)
            return 0

    async def panel_entries(self, *, limit: int = 100) -> list[Mapping[str, Any]]:
        """面板列表用：**按当前模型**取条目，形状统一成 ``{hash, scope, ...}``。

        ★ 判据必须与匹配层 / 写入层**同源**（`split_lists_ready`）：各判一次、
        判法不一致，面板就会显示一份"匹配其实不认"的清单 —— 那比空白更糟
        （用户会以为删掉某条就解除了，实际没有）。

        没走分表时退回旧表：老库升级那一刻面板必须还能看到东西。
        """
        if await self.split_lists_ready():
            lister = getattr(self._store, "list_recent_image_items", None)
            if callable(lister):
                try:
                    return list(await lister(max(1, int(limit or 100))))
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "[N-Guard] 读取分表条目失败（回退旧表）：%s",
                        type(exc).__name__,
                    )
        return await self.entries()

    async def has_phash_entry(self, group_ref: str = "") -> bool:
        """本群生效的表里，**有没有带感知指纹的条目**（决定要不要给入站图片算指纹）。

        ★ 判据必须与 :meth:`match_lists` **同源**。2026-10-22 真机缺陷就是这么来的：
        这里原先只看 `entries()`（**旧单表**），而群内命令早已写进**新三表** ⇒
        永远判成"没有指纹" ⇒ 入站图片**根本不计算指纹** ⇒ 感知轨永远没有输入。
        用户看到的现象：「同一张图，勾原图发能拦、不勾（重新压缩过）就检测不到」。

        任何"判断不了"的情况一律返回 ``True``（→ 多算一次）：把感知轨整条关掉
        才是真正的静默失效。
        """
        if self._store is None:
            return True
        try:
            ready = await self.split_lists_ready()
        except Exception:  # noqa: BLE001 —— 连"走哪套表"都判不出来
            return True
        if ready:
            probe = getattr(self._store, "has_phash_for_group", None)
            if not callable(probe):
                #: 分了表却问不了 ⇒ 多算，别静默关掉。
                _log.warning("[N-Guard] 存储不支持 has_phash_for_group，按「有指纹」处理")
                return True
            try:
                return bool(await probe(str(group_ref or "")))
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "[N-Guard] 查询指纹是否存在失败（按「有指纹」处理）：%s",
                    type(exc).__name__,
                )
                return True
        #: 还没迁移（老库 / 迁移失败）⇒ 匹配走的就是旧表，判据也必须看旧表。
        getter = getattr(self._store, "list_image_hashes", None)
        if not callable(getter):
            return True
        try:
            rows = await getter(group_ref=str(group_ref or ""))
        except Exception:  # noqa: BLE001
            return True
        return any(str(row.get("phash") or "") for row in rows or ())

    async def entries(self, *, group_ref: str = "") -> list[Mapping[str, Any]]:
        if self._store is None:
            return []
        try:
            return list(await self._store.list_image_hashes(group_ref=str(group_ref or "")))
        except Exception as exc:
            _log.warning("[N-Guard] 列出图片黑名单失败：%s", type(exc).__name__)
            return []
