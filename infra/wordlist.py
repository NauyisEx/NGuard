"""词表匹配服务 —— 按**词表实体**（list）匹配，不再有"固定种类"。

新模型（唯一依据：``deliverables/词表系统设计-v0.64.0-2026-10-13.md`` §3/§12/§13）
-----------------------------------------------------------------------------
旧模型把词表写死成三种 ``kind``（blacklist / sensitive / danger），"生效群"与
"后果"散落在分群开关上。新模型里**每份词表是一个实体**：自带生效群 / 后果 /
词条。于是匹配层的输入从"kind + group_ref"变成"**一串词表定义**"，
输出从"命中词"变成"**命中的那些表**"（形状见设计 §13.1）。

* ``match_lists(text, lists=...)`` —— 判定层入口：对每份给定的词表匹配它的词条，
  返回命中的那些表（元数据 + 命中词，命中词**最多 5 条**）；
* ``effective_count(list_id)`` / ``preview_hits(list_id, ...)`` —— 面板只读查询。

"哪些表对该群生效"由**数据层**回答（``store.defs_for_group``，见 §2 闸门 5/6），
本模块只负责"给定这些表，文本命中了什么"。

存储与性能
----------
词条按 ``list_id`` 分表存（``word_list_entries``，见 :mod:`infra.storage_wordlists`），
**不放配置**：几万到几十万条的表放 JSON 会让面板卡死、启动变慢。

匹配用 AC 自动机（``core/matcher.py``），复杂度与词表规模**无关**；
自动机**按 list_id 构建并长期缓存**，只在**全局词表版本号**变化时重建：

* 版本号由一个 ``kv`` 键承载（任何词表/词条/生效群的写操作都会 bump 它）——
  一次写入让**所有**表重建，粒度粗但语义简单、绝不会"改了词不生效"；
* 缓存**有界**（:data:`MAX_CACHED_LISTS`）：词表可能很多，不设上限就是内存泄漏；
  超限淘汰最旧并在 :attr:`evicted` 里如实计数（**淘汰必须可见**）。

构建与词条读取都发生在**线程池**里：十万词的构建是 CPU 密集操作，
放在事件循环里会让整个机器人在构建期间不响应消息。

归一：**词条与送审文本走同一套**（:func:`core.validator.normalize_for_match`）
--------------------------------------------------------------------------
NFKC（全角折半角）+ 大小写折叠 + 空白折叠。两侧同源才不会出现"**配了却不生效**"：
词表写 ``ABC``、群里发 ``abc``，若不归一就永远匹配不上，且**不报错**（还是个绕过面）。
归一后为空的词条会**跳过并计数上报**，绝不静默丢。
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any, Mapping, Sequence

from core import review_defaults as defaults
from core import wordlist_norm as wn
from core import zh_variants
from core.wordlist_detectors import (
    DETECTOR_KEYWORD,
    PUBLIC_PERSONAL_INFO_CATEGORY,
    detector_type_of,
    is_id_card_detector,
)
from core.keys import (
    ADV_WORDLIST_FUZZY_BUDGET_MS,
    ADV_WORDLIST_FUZZY_MAX_CHARS,
    ADV_WORDLIST_MATCH_LEVEL,
    ADV_WORDLIST_MAX_WORDS_PER_LIST,
)
from core.log import get_logger
from core.matcher import AhoCorasick
from core.validator import has_cjk
# 复用写入侧的同一个去重函数 —— 见 _load_words 的说明。
from infra.storage_words import _clean_words

_log = get_logger()

#: ``wl_hits`` 里每份表最多带几个命中词（够展示/播报）。见设计 §13.1。
HITS_DISPLAY_MAX = 5

#: 自动机缓存的最大条目数（按 list_id）。有界是纪律：不设上限的缓存就是内存泄漏。
#: 超限淘汰**最旧**（LRU），并在 :attr:`evicted` 里累计 —— 淘汰必须可见。
MAX_CACHED_LISTS = 128

#: 单份词表**加载词条**的上限（防御性安全阀，不是业务限制）。
#:
#: 设计 §12 明确的量级是"十万词"。这里给到 20 万：正常表远达不到，
#: 而万一库里被塞进一份病态巨表，也能避免把这台机器人的内存吃光。
#: 触顶时**截断并如实上报**（``capped=True`` + 日志）——绝不静默少算。
MAX_WORDS_PER_LIST = 200_000

#: ``list_entries`` 分页读词条时每页的条数（数据层把它钳到 1..500）。
ENTRY_PAGE_LIMIT = 500

#: 版本号读取的本地缓存时长（秒）。
#: 每条消息都查一次版本号会给数据库带来无谓压力；键变更后最多这么多秒生效。
#: （面板保存后会主动调 :meth:`WordMatcher.invalidate`，无需等它过期。）
VERSION_CACHE_SECONDS = 5.0

#: 去噪通道 / 数字通道的**单条文本长度上限**（字符）。
#:
#: 那两条通道要把文本再归一/去噪两遍，成本与长度成正比。超过上限就**只用严格通道**
#: 并计数上报（:attr:`WordMatcher.fuzzy_skipped_long`）—— 宁可少挡一条长消息，
#: 也不让"每条消息多扫两遍"把事件循环拖慢。旋钮在 ``advanced.wordlist_fuzzy_max_chars``。
DEFAULT_FUZZY_MAX_CHARS = defaults.AUDIT_CHARS

#: 单条消息在额外通道上的**扫描时间预算**（毫秒）。
#:
#: 超了就把本条的额外通道**放弃并计数**（:attr:`WordMatcher.fuzzy_budget_hits`），
#: 不是抛异常、也不是静默变慢。旋钮在 ``advanced.wordlist_fuzzy_budget_ms``。
DEFAULT_FUZZY_BUDGET_MS = 100.0


def _hit_item(definition: Mapping[str, Any], hits: Sequence[str]) -> dict[str, Any]:
    """把"一份命中的词表"翻译成设计 §13.1 的**每一项**（键与顺序都照契约）。

    返回 ``hit_count`` = 该表命中的**词条真实数**（不受展示上限影响）——
    有了它"截断"才有可见数字（播报才敢说"命中 37 个词（列前 5 个）"）。
    ``hits`` 截到 :data:`HITS_DISPLAY_MAX` —— **只影响展示**，不影响
    ``hit_count``，也不影响"命中了几份表"。

    ★ ``mute_seconds``：**没勾禁言的表一律回 0**（2026-10-13 真机事故换来的收窄）
    ------------------------------------------------------------------
    那件事：用户在「危险词」表里配了 **1 秒**禁言，实际却被禁了 **600 秒**。
    根因是"没勾禁言的表也把自己的 ``mute_seconds`` 交出去"，而下游对它取最大值
    （黑名单表的这个列里存着建表默认值 600 ⇒ 把 1 秒抬成 10 分钟）。

    下游已经改成"只对要求禁言的表取最大值"了。这里再收一层，是为了**别让一个
    "本次语义上不存在的值"继续在材料里流通** —— 下游只要有人忘了判 ``mute``，
    就会被它坑第二次。**没勾禁言 ⇒ 这个字段就是 0**，语义与数值一致。
    """
    return {
        "list_id": int(definition.get("id") or 0),
        "name": str(definition.get("name") or ""),
        "recall": bool(definition.get("recall")),
        #: ★ 词表自己的第 4 类处置后果：**群内通知**（在群里说一句"命中词表 X"）。
        #: 它与群策略级的「群内警告」是**同一条动作**（``ActionKind.WARN``）——
        #: 这里只如实带出"这份表勾没勾它"，怎么执行由决策/动作层决定。
        "warn": bool(definition.get("warn")),
        "notify": bool(definition.get("notify")),
        "mute": bool(definition.get("mute")),
        "mute_seconds": (
            int(definition.get("mute_seconds") or 0)
            if definition.get("mute")
            else 0
        ),
        "severity": int(definition.get("severity") or 0),
        "hit_count": len(hits),
        "hits": tuple(hits[:HITS_DISPLAY_MAX]),
    }


def hit_item_for_definition(
    definition: Mapping[str, Any],
    hits: Sequence[str],
    *,
    hit_count: int | None = None,
) -> dict[str, Any]:
    """构造统一本地命中项；正则与内置规则不携带命中原文。"""
    item = _hit_item(definition, hits)
    detector = detector_type_of(definition)
    hit_type = str(definition.get("hit_type") or "").strip()
    if not hit_type:
        hit_type = "wordlist" if detector == DETECTOR_KEYWORD else "builtin"
    item["hit_type"] = hit_type
    item["hit_key"] = str(
        definition.get("hit_key") or f"wordlist:{int(definition.get('id') or 0)}"
    )
    if detector != DETECTOR_KEYWORD:
        item["detector_type"] = detector
        item["hits"] = ()
        if is_id_card_detector(detector):
            item["public_category"] = (
                str(definition.get("public_category") or "") or PUBLIC_PERSONAL_INFO_CATEGORY
            )
        if hit_count is not None:
            item["hit_count"] = max(0, int(hit_count))
    if definition.get("sensitive"):
        item["sensitive"] = True
    if definition.get("public_category"):
        item["public_category"] = str(definition.get("public_category") or "")
    if definition.get("rule_key"):
        item["rule_key"] = str(definition.get("rule_key") or "")
    return item


async def _no_hits(_haystack: str) -> list[str]:
    """"一个词都没有"时用的空匹配器。

    刻意**不建空自动机**：空自动机会让"每段文本都命中 0"，与"真的没配词"
    在结果上无法区分；而这里保留 :meth:`WordMatcher._scan_texts` 的扫描外壳，
    于是 ``scanned`` / ``capped`` 的口径与别的入口完全一致
    （"没有词"这件事由 ``word_count == 0`` 如实表达）。
    """
    return []


class _Bundle:
    """一份词表在**某个档位**下的三条通道（构建一次、长期缓存）。

    * ``strict``：严格通道自动机，模式串 = 归一后的原词条；
    * ``cjk`` + ``cjk_map``：去噪通道，模式串 = 去噪形态，``cjk_map`` 把它翻回原词条；
    * ``numeric`` + ``num_map``：数字通道，同上。

    ★ 三条通道**分开建自动机**，是因为它们吃的词条集合不同（英文词条进不了去噪通道、
    混字母的进不了数字通道）。混在一起建一台就会"英文词条被去噪成空串"或
    "``广告abc`` 退化成 ``广告`` 过度命中"。
    """

    __slots__ = ("level", "words", "capped", "strict", "cjk", "cjk_map", "numeric", "num_map")

    def __init__(
        self,
        *,
        level: int,
        words: int,
        capped: bool,
        strict: AhoCorasick,
        cjk: AhoCorasick | None,
        cjk_map: dict[str, str],
        numeric: AhoCorasick | None,
        num_map: dict[str, str],
    ) -> None:
        self.level = int(level)
        self.words = int(words)
        self.capped = bool(capped)
        self.strict = strict
        self.cjk = cjk
        self.cjk_map = cjk_map
        self.numeric = numeric
        self.num_map = num_map

    @property
    def empty(self) -> bool:
        """三条通道都没有模式串 ⇒ 永远不会命中（与"没配词"同义）。"""
        if self.strict:
            return False
        if self.cjk is not None and self.cjk:
            return False
        if self.numeric is not None and self.numeric:
            return False
        return True

    def sizes(self) -> dict[str, int]:
        return {
            "strict": self.strict.size,
            "cjk": self.cjk.size if self.cjk is not None else 0,
            "numeric": self.numeric.size if self.numeric is not None else 0,
        }


def _automaton_for(mapping: Mapping[str, str]) -> tuple[AhoCorasick | None, dict[str, str]]:
    """``{形态: 原词}`` ⇒ ``(自动机, 反查表)``；空表 ⇒ ``(None, {})``（不建空自动机）。"""
    if not mapping:
        return None, {}
    #: 保序：同一批词、同一段文本的命中顺序**可复现**
    return AhoCorasick(tuple(mapping)), dict(mapping)


def _split_words_sync(raw: Sequence[str], level: int, table: Mapping[str, str]) -> dict[str, Any]:
    """``_clean_words`` + 分通道，一次做完（整体丢线程池，别在事件循环里跑）。"""
    return wn.split_words(_clean_words(raw), level, table)


def _build_bundle(split: Mapping[str, Any], *, capped: bool) -> _Bundle:
    """按 :func:`core.wordlist_norm.split_words` 的结果建三条通道。"""
    strict = AhoCorasick(tuple(split.get("strict") or ()))
    cjk, cjk_map = _automaton_for(split.get("cjk") or {})
    numeric, num_map = _automaton_for(split.get("numeric") or {})
    return _Bundle(
        level=int(split.get("level") or 0),
        words=len(split.get("strict") or ()),
        capped=capped,
        strict=strict,
        cjk=cjk,
        cjk_map=cjk_map,
        numeric=numeric,
        num_map=num_map,
    )


class WordMatcher:
    """词表匹配服务。**每份词表一台 AC 自动机，按全局版本号重建。**"""

    def __init__(
        self,
        store: Any = None,
        *,
        settings: Any = None,
        data_dir: Any = None,
        max_cached_lists: int = MAX_CACHED_LISTS,
    ) -> None:
        self._store = store
        #: 配置来源。``None`` ⇒ 用模块默认档位（测试里大量 ``WordMatcher(store)`` 就是这样，
        #: 所以**必须**允许不传，否则等于把所有既有测试都改成必须配 settings）。
        self._settings = settings
        #: 数据目录（读可选的 ``zh_variants.txt``）。``None`` ⇒ 只用内置繁简表。
        #: v0.69.0 起正常运行时会用 :meth:`set_extra_text` 注入 DB 里的用户补充表；
        #: ``data_dir`` 只保留给一次性迁移/测试兼容。
        self._data_dir = data_dir
        #: 用户补充表原文（DB ``user_assets`` 的 ``zh_variants``）。``None`` ⇒ 还没注入，
        #: 走旧的 ``data_dir/zh_variants.txt`` 回退。
        self._extra_text: str | None = None
        #: list_id → (版本号, 档位, 三通道)。``OrderedDict`` 用来做 LRU 淘汰。
        #: ★ 档位**进缓存键**：改了档位必须重建，否则"改了面板没生效"。
        self._cache: OrderedDict[int, tuple[int, int, _Bundle]] = OrderedDict()
        self._max_cached = max(1, int(max_cached_lists))
        #: 因缓存上限被淘汰的次数（诊断用 —— 淘汰必须可见）。
        self._evicted = 0
        self._version: int = -1
        self._version_at: float = 0.0
        self._lock = asyncio.Lock()
        #: 繁简表（内置 + ``data/zh_variants.txt``）：首次用到时构建一次。
        self._table_cache: dict[str, str] | None = None
        self._variant_error = ""
        #: 额外通道的**跳过计数**（"跳过"不变成数字就等于没做这件事）。
        self._fuzzy_skipped_long = 0
        self._fuzzy_budget_hits = 0
        self._fuzzy_warned = False

    # -- 配置 ---------------------------------------------------------------

    def level(self) -> int:
        """当前匹配档位（每次读配置：面板改完立刻生效，重建由缓存键保证）。"""
        if self._settings is None:
            return wn.DEFAULT_LEVEL
        try:
            raw = self._settings.get_int(ADV_WORDLIST_MATCH_LEVEL, wn.DEFAULT_LEVEL)
        except Exception:  # 配置探针坏掉不许拖塌匹配
            return wn.DEFAULT_LEVEL
        return wn.level_of(raw, wn.DEFAULT_LEVEL)

    def level_of_def(self, definition: Any) -> int:
        """某份词表定义**实际生效**的档位。

        ``match_level`` 为 ``-1``（或拿不到）⇒ 跟随全局默认。★ 不要写成
        ``int(x or -1)``：``0``（严格档）会被 ``or`` 当成假值吞掉，
        结果"选了严格档却按全局跑" —— 一个只有 0 才会触发的静默错。
        """
        raw: Any = -1
        if isinstance(definition, Mapping):
            raw = definition.get("match_level", -1)
        if raw is None:
            raw = -1
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = -1
        return self.level() if value < 0 else wn.level_of(value)

    async def list_level(self, list_id: int) -> int:
        """按 ``list_id`` 问库要它自己的档位（试算 / 生效条数用）。"""
        if self._store is None:
            return self.level()
        getter = getattr(self._store, "get_def", None)
        if not callable(getter):
            return self.level()
        try:
            definition = await getter(int(list_id))
        except Exception:
            return self.level()
        return self.level_of_def(definition)

    def _max_words_per_list(self) -> int:
        if self._settings is None:
            return MAX_WORDS_PER_LIST
        try:
            return max(1, int(self._settings.get_int(
                ADV_WORDLIST_MAX_WORDS_PER_LIST, MAX_WORDS_PER_LIST, minimum=1
            )))
        except Exception:
            return MAX_WORDS_PER_LIST

    def _fuzzy_max_chars(self) -> int:
        if self._settings is None:
            return DEFAULT_FUZZY_MAX_CHARS
        try:
            return max(0, self._settings.get_int(ADV_WORDLIST_FUZZY_MAX_CHARS, DEFAULT_FUZZY_MAX_CHARS))
        except Exception:
            return DEFAULT_FUZZY_MAX_CHARS

    def _fuzzy_budget_ms(self) -> float:
        if self._settings is None:
            return DEFAULT_FUZZY_BUDGET_MS
        try:
            return max(0.0, float(self._settings.get_float(ADV_WORDLIST_FUZZY_BUDGET_MS, DEFAULT_FUZZY_BUDGET_MS)))
        except Exception:
            return DEFAULT_FUZZY_BUDGET_MS

    def set_extra_text(self, text: str | None) -> None:
        """注入用户繁简补充表（DB 里的原文），并让下一次匹配重建繁简表。

        Args:
            text: ``user_assets.zh_variants`` 的原始文本；``None`` 表示清空（仅内置表）。

        Notes:
            这是"面板保存后立即生效"的落点：清缓存 + 重置错误，下一次匹配走
            :meth:`_table` 重建。解析非法时不会抛，错误由 ``_table`` 记录并
            通过 :attr:`variant_error` 暴露。
        """
        self._extra_text = None if text is None else str(text)
        self._table_cache = None
        self._variant_error = ""

    def _table(self) -> dict[str, str]:
        """繁简表。加载失败**不静默**：记 warning 并在 :meth:`stats` 里如实暴露。"""
        if self._table_cache is None:
            if self._extra_text is not None:
                extra, error = zh_variants.parse_text(self._extra_text)
                source = "面板/DB 的繁简补充表"
            else:
                extra, error = zh_variants.load_extra(self._data_dir)
                source = zh_variants.USER_FILE
            if error:
                self._variant_error = str(error)
                _log.warning(
                    "[N-Guard] 繁简扩展表（%s）解析失败，本次只用内置表（%d 组）：%s",
                    source,
                    len(zh_variants.PAIRS),
                    error,
                )
            self._table_cache = wn.build_table(extra)
        return self._table_cache

    @property
    def variant_error(self) -> str:
        return self._variant_error

    @property
    def fuzzy_skipped_long(self) -> int:
        """因**文本过长**而只用严格通道的次数。"""
        return self._fuzzy_skipped_long

    @property
    def fuzzy_budget_hits(self) -> int:
        """因**耗时超预算**而放弃额外通道的次数。"""
        return self._fuzzy_budget_hits

    def _note_fuzzy_skip(self, reason: str, detail: str) -> None:
        """跳过要**可见**，但不能刷屏：第一次就告警，之后只计数（统计在 :meth:`stats`）。"""
        if self._fuzzy_warned:
            return
        self._fuzzy_warned = True
        _log.warning(
            "[N-Guard] 词表额外通道已开始跳过（%s：%s）；后续同类跳过只累计计数，"
            "可在「总览 → 诊断详情」或 advanced 配置里调整上限",
            reason,
            detail,
        )

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    @property
    def evicted(self) -> int:
        """累计淘汰的自动机数量（缓存上限生效的证据）。"""
        return self._evicted

    # -- 匹配 ---------------------------------------------------------------

    async def match_lists(
        self, text: str, *, lists: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """对 ``lists`` 里每份词表匹配 ``text``，返回**命中的那些表**。

        返回项的形状 = 设计 §13.1 的每一项（``hits`` 去重、保序、最多 5 条）；
        顺序 = **按 severity 降序、再按 list_id 升序**（契约 §13.1）。
        未命中的表**不出现**在结果里。

        **永不抛异常**：单份表匹配失败只跳过它并记一条 warning（不阻断本次审核，
        但留痕）—— 与既有"匹配失败不阻断、但必须留痕"的铁律一致。
        """
        if not isinstance(text, str) or not text.strip():
            return []
        if not lists:
            return []
        #: ★ 档位是**每张表**的（v0.66.7）：同一批文本要按各自的档位折叠 ——
        #: 用全局档位折一次给所有表用，会让"表 A 选了严格档"实际上按别的档跑。
        #: 但同一档位只折一次（多数群只有 1–2 种档位）。
        folded: dict[int, str] = {}

        def _haystack_for(level: int) -> str:
            cached = folded.get(level)
            if cached is None:
                cached = wn.fold(text, level, self._table())
                folded[level] = cached
            return cached

        out: list[dict[str, Any]] = []
        for definition in lists:
            if not isinstance(definition, Mapping):
                continue
            list_id = int(definition.get("id") or 0)
            if list_id <= 0:
                continue
            level = self.level_of_def(definition)
            haystack = _haystack_for(level)
            if not haystack:
                continue
            try:
                hits = await self._hits_for_list(haystack, list_id, level)
            except Exception as exc:
                _log.warning(
                    "[N-Guard] 词表匹配失败（已跳过该表）：list_id=%s %s",
                    list_id,
                    type(exc).__name__,
                )
                continue
            if hits:
                out.append(hit_item_for_definition(definition, hits))
        # 顺序是契约的一部分（WS-3b 据此取"最严重的那份"）。
        out.sort(key=lambda item: (-int(item["severity"]), int(item["list_id"])))
        return out

    async def _hits_for_list(
        self, haystack: str, list_id: int, level: int | None = None
    ) -> list[str]:
        """某份词表在一段**已归一**文本上的命中词。

        Args:
            level: 档位。``None`` ⇒ 用当前配置（真命中与"试算"走同一条路）。
                显式传入是给"面板上还没保存就想看效果"的场景 ——
                判据代码**完全同一份**，差异只有档位，不是两套实现。
        """
        bundle = await self._bundle(list_id, self.level() if level is None else level)
        if bundle is None or bundle.empty:
            return []
        return await self._hits_bundle(bundle, haystack)

    async def _hits_bundle(self, bundle: _Bundle, haystack: str) -> list[str]:
        """三条通道依次扫，命中**按原词条**合并（去重、保序）。

        ★ 三段防线的顺序是有意的：严格通道**永远**跑（它是历史口径，不能被档位削弱）；
        额外通道受"长度上限"和"时间预算"两道闸门约束，被闸住就**计数 + 告警一次**。
        """
        hits = self._hits_with_automaton(bundle.strict, haystack) if bundle.strict else []
        if bundle.level < wn.LEVEL_DENOISE:
            return hits
        table = self._table()
        cap = self._fuzzy_max_chars()
        if cap and len(haystack) > cap:
            self._fuzzy_skipped_long += 1
            self._note_fuzzy_skip("文本过长", f"{len(haystack)} 字 > 上限 {cap} 字")
            return hits
        budget = self._fuzzy_budget_ms()
        started = time.perf_counter()
        seen = set(hits)
        for automaton, mapping, shape_of in (
            (bundle.cjk, bundle.cjk_map, wn.denoise),
            (bundle.numeric, bundle.num_map, wn.numeric_text),
        ):
            if automaton is None:
                continue
            if budget and (time.perf_counter() - started) * 1000.0 > budget:
                self._fuzzy_budget_hits += 1
                self._note_fuzzy_skip("耗时超预算", f"预算 {budget:g} ms")
                break
            shape = shape_of(haystack, bundle.level, table)
            if not shape:
                continue
            for token in self._hits_with_automaton(automaton, shape):
                original = mapping.get(token, token)
                if original not in seen:
                    seen.add(original)
                    hits.append(original)
        return hits

    @staticmethod
    def _hits_with_automaton(automaton: AhoCorasick, haystack: str) -> list[str]:
        """用一台自动机在一段文本上取命中词 —— **全项目唯一的命中口径**。

        为什么单独抽成静态方法（2026-10-13）：命中口径**有两处要用** ——
        "按已落库的 list_id"（真匹配 / 面板试算）与"按**还没落库**的词集合"
        （导入预演）。后者若自己抄一遍，两份口径就会各自演化，而表现是
        "**导入预演说会命中、真命中不命中**"——**不报错**，正是本项目最忌讳
        的静默失效。所以口径只写这一份，调用方只提供"用哪台自动机"。

        包含"词内插空格"变体那一遍：``广 告`` 绕过 ``广告`` 是最朴素的绕过手法。
        但只认**含 CJK 的**额外命中 —— 把 ``ab cd`` 折叠成 ``abcd`` 去匹配英文词
        会造成误报。
        """
        hits = automaton.find_all(haystack)
        bare = "".join(haystack.split())
        if bare and bare != haystack:
            for word in automaton.find_all(bare):
                if has_cjk(word) and word not in hits:
                    hits.append(word)
        return hits

    # -- 缓存 ---------------------------------------------------------------

    async def _bundle(self, list_id: int, level: int) -> _Bundle | None:
        """取某份词表在 ``level`` 档位下的三通道；**版本号或档位**变了才重建。

        构建（含逐词归一/去噪/数字折叠）在线程池里执行 —— 十万词量级是 CPU 密集操作。
        """
        if self._store is None:
            return None
        version = await self._current_version()
        cached = self._cache.get(list_id)
        if cached is not None and cached[0] == version and cached[1] == level:
            self._cache.move_to_end(list_id)
            return cached[2]

        async with self._lock:
            # 双检：等锁期间可能已被别的协程重建
            cached = self._cache.get(list_id)
            if cached is not None and cached[0] == version and cached[1] == level:
                self._cache.move_to_end(list_id)
                return cached[2]
            try:
                split, capped = await self._load_words(list_id, level)
            except Exception as exc:
                _log.warning(
                    "[N-Guard] 读取词表词条失败（沿用旧自动机）：list_id=%s %s",
                    list_id,
                    type(exc).__name__,
                )
                if cached is None:
                    return None
                if cached[1] != level:
                    # 旧缓存是**别的档位**的：拿它顶替会让"改了档位没生效"且查不出来
                    _log.warning(
                        "[N-Guard] 旧自动机档位为 %s、本次要求 %s，**不复用**（本次该表不参与匹配）",
                        cached[1],
                        level,
                    )
                    return None
                return cached[2]
            if capped:
                _log.warning(
                    "[N-Guard] 词表 list_id=%s 词条数超过上限 %d，**已截断**"
                    "（超出的词不会参与匹配）",
                    list_id,
                    self._max_words_per_list(),
                )
            # 构建是 CPU 密集（十万词量级），丢线程池避免卡住事件循环
            bundle = await asyncio.to_thread(_build_bundle, split, capped=capped)
            self._cache[list_id] = (version, level, bundle)
            self._cache.move_to_end(list_id)
            while len(self._cache) > self._max_cached:
                evicted_id, _ = self._cache.popitem(last=False)
                self._evicted += 1
                _log.info(
                    "[N-Guard] 词表自动机缓存达上限 %d，淘汰最旧 list_id=%s"
                    "（累计淘汰 %d；下次用到会重建）",
                    self._max_cached,
                    evicted_id,
                    self._evicted,
                )
        sizes = bundle.sizes()
        _log.info(
            "[N-Guard] 已重建词表自动机：list_id=%s 档位=%s 词条=%d"
            "（严格 %d / 去噪 %d / 数字 %d）节点=%d",
            list_id,
            bundle.level,
            bundle.words,
            sizes["strict"],
            sizes["cjk"],
            sizes["numeric"],
            bundle.strict.nodes,
        )
        return bundle

    async def _load_words(self, list_id: int, level: int) -> tuple[dict[str, Any], bool]:
        """读某份词表**已启用**的全部词条，按档位分通道后返回 ``(分通道结果, 是否被上限截断)``。

        分页读（``list_entries`` 单页上限 500），直到读完 ``total``。
        ★ 这里是与命中判定**同一条加载路径** —— ``effective_count`` / 自动机构建
        都走它，所以面板显示的"生效 N 条"与"真能命中的词"是同一批。

        ★★ **词条与送审文本走同一套归一**（:func:`core.validator.normalize_for_match`：
        NFKC 全角折半角 + 大小写折叠 + 空白折叠）。不这样做就会出现"**配了却不生效**"：
        词表里写 ``ABC``，群里发 ``abc``（或平台把大写字折成小写），
        自动机永远匹配不上 —— 而且**不报错**，顺带还是一个绕过面
        （大小写 / 全角变体天然躲开匹配）。``keyword_list`` 与正则那两条通道
        本来就是这么比的，这里统一到同一口径。

        归一带来的三个后果都**如实处理**：

        * 归一后为**空串**的词条 ⇒ **跳过并计数上报**（不许静默丢）；
        * 归一后**重复**的词条 ⇒ 去重（本来就要去重）；
        * 命中词返回的是**归一后**的形态（与比对口径一致）。

        Raises:
            RuntimeError: **首页为空但总数为正** —— 那是"读到了矛盾结果"，
                视为失败。若把它当成"这份表是空的"缓存下来，就会变成
                "词表看起来在生效、却永远不命中"的静默失效。
        """
        assert self._store is not None
        raw: list[str] = []
        limit = self._max_words_per_list()
        offset = 0
        capped = False
        first = True
        while True:
            rows, total = await self._store.list_entries(
                list_id, offset=offset, limit=ENTRY_PAGE_LIMIT
            )
            if first and not rows and int(total) > 0:
                raise RuntimeError("词条读取为空但总数为正")
            first = False
            if not rows:
                break
            for row in rows:
                if not row.get("enabled", True):
                    continue
                word = str(row.get("word") or "")
                if not word:
                    continue
                if len(raw) >= limit:
                    capped = True
                    break
                raw.append(word)
            if capped:
                break
            offset += len(rows)
            if offset >= int(total):
                break

        split = await asyncio.to_thread(_split_words_sync, raw, level, self._table())
        dropped = int(split.get("empty") or 0)
        symbols = int(split.get("symbol") or 0)
        if dropped or symbols:
            _log.warning(
                "[N-Guard] 词表 list_id=%s 有 %d 条词条归一后为空、%d 条只剩符号，**已跳过**"
                "（前者永远无法命中；后者会命中几乎所有消息，请检查词条内容）",
                list_id,
                dropped,
                symbols,
            )
        return split, capped

    async def _current_version(self) -> int:
        """读词表版本号（带短时缓存，避免每条消息都查库）。"""
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._version >= 0 and (now - self._version_at) < VERSION_CACHE_SECONDS:
            return self._version
        try:
            self._version = int(await self._store.wordlist_version())
        except Exception:
            self._version = 0
        self._version_at = now
        return self._version

    def invalidate(self) -> None:
        """主动让缓存失效（面板保存词表后调用，无需等版本缓存过期）。"""
        self._cache.clear()
        self._version = -1
        self._version_at = 0.0

    # -- 面板只读查询（不写任何东西、不触发任何动作）------------------------

    async def effective_count(self, list_id: int) -> tuple[int, bool]:
        """某份词表**实际生效**的词条数，以及是否被加载上限截断。

        面板拿它回答"我这份词表到底有几条在管事"。★ 与命中判定**同源**：
        走的是同一个 :meth:`_load_words`（同样的 ``enabled=1``、同样的
        :func:`infra.storage_words._clean_words` 去重、同样的
        :func:`core.validator.normalize_for_match` 归一、同样的上限）——
        否则面板显示一个数、实际命中的是另一批词。

        Returns:
            ``(生效条数, 是否被配置的单表加载上限截断)``。
        """
        if self._store is None:
            return 0, False
        try:
            own = await self.list_level(int(list_id))
            split, capped = await self._load_words(int(list_id), own)
        except Exception as exc:
            _log.warning(
                "[N-Guard] 统计词表生效条数失败：list_id=%s %s", list_id, type(exc).__name__
            )
            return 0, False
        return len(split.get("strict") or ()), capped

    async def preview_hits(
        self, list_id: int, *, texts: Any = (), max_texts: int = 500, level: int | None = None
    ) -> dict[str, Any]:
        """**纯只读**试算：这份词表对这批文本会命中哪些词、命中几条。

        判据必须与**真命中**逐字一致，所以每个文本都调**同一个**
        :meth:`_hits_for_list` → :meth:`_hits_with_automaton`
        （文本的归一只在 :meth:`_scan_texts` 里做一次，不另做一套，
        以免"试算归一套、真命中归另一套"）。

        **不写任何东西、不触发任何动作** —— 这是试算，不是一次"演练处置"。

        Args:
            texts: 待试算的文本（字符串，或字符串序列）。
            max_texts: 扫描条数上限。超过时 ``capped=True`` **如实上报**，绝不静默少算。

        Returns:
            ``{"scanned": 实际扫描条数, "capped": 是否因上限截断,
            "hit_messages": 命中消息数, "hit_words": {词: 命中消息数}}``。
        """

        current = (
            await self.list_level(int(list_id)) if level is None else wn.level_of(level)
        )

        async def _by_list(haystack: str) -> list[str]:
            return await self._hits_for_list(haystack, int(list_id), current)

        out = await self._scan_texts(_by_list, texts=texts, max_texts=max_texts, level=current)
        out["level"] = current
        out["level_label"] = wn.level_label(current)
        bundle = await self._bundle(int(list_id), current)
        out["channels"] = bundle.sizes() if bundle is not None else {}
        return out

    async def preview_hits_for_words(
        self, words: Any, *, texts: Any = (), max_texts: int = 500, level: int | None = None
    ) -> dict[str, Any]:
        """按**词集合**试算 —— 给"词条还没落库"的场景用（导入预演）。

        为什么需要它（2026-10-13，导入预演实测发现）：:meth:`preview_hits` 只接受
        **已落库的 ``list_id``**，而导入预演时词条还在内存里、根本没有 id。
        面板层一度自己抄了一套"建自动机 + 扫历史"的实现 —— 那正是
        "同一个效果两处实现 ⇒ 必然漂移"，而漂移的表现是"**预演说会命中、
        真命中不命中**"（不报错）。⇒ 出口收在这里：
        **同一个扫描循环** :meth:`_scan_texts`、**同一个命中口径**
        :meth:`_hits_with_automaton`，差异只有"用哪台自动机"。

        词条处理与 :meth:`_load_words` **同源同口径**：
        每个词过 :func:`core.validator.normalize_for_match`（NFKC + casefold +
        空白折叠）—— 词表里写 ``ABC`` 而群里发 ``abc`` 必须能命中，
        不归一就是"配了却不生效"，还顺带是个绕过面。归一后为空 / 重复的词
        **丢掉并计数上报**，不许静默参与匹配。
        超过配置的单表加载上限时**截断并如实上报** ``words_capped``。

        Args:
            words: 待试算的词条（字符串序列）。
            texts: 用来扫的文本（通常是一批历史消息）。
            max_texts: 扫描条数上限。

        Returns:
            与 :meth:`preview_hits` 同形的字典，另加
            ``word_count``（真正参与匹配的词数）与 ``words_capped``。
        """
        current = self.level() if level is None else wn.level_of(level)
        raw = [str(w) for w in (words or ()) if isinstance(w, (str, int, float))]
        limit = self._max_words_per_list()
        capped = len(raw) > limit
        split = await asyncio.to_thread(
            _split_words_sync, raw[:limit], current, self._table()
        )
        bundle = await asyncio.to_thread(_build_bundle, split, capped=capped)

        if bundle.empty:
            # 一个有效词都没有：仍要走同一套外壳（capped / scanned 口径一致），
            # 但不能建空自动机 —— 空自动机会让"每段文本都命中 0"，看起来像正常结果。
            out = await self._scan_texts(_no_hits, texts=texts, max_texts=max_texts, level=current)
        else:

            async def _by_words(haystack: str) -> list[str]:
                return await self._hits_bundle(bundle, haystack)

            out = await self._scan_texts(_by_words, texts=texts, max_texts=max_texts, level=current)
        out["word_count"] = bundle.words
        out["words_capped"] = capped
        out["level"] = current
        out["level_label"] = wn.level_label(current)
        out["channels"] = bundle.sizes()
        return out

    async def _scan_texts(
        self, matcher: Any, *, texts: Any = (), max_texts: int = 500, level: int | None = None
    ) -> dict[str, Any]:
        """试算的**唯一扫描循环**；``matcher(haystack) -> 命中词`` 由调用方给。

        抽出来的理由见 :meth:`preview_hits_for_words`：两个入口的
        "归一 / 上限截断 / 统计口径"必须**逐字一致**。

        **不写任何东西、不触发任何动作**；``max_texts`` 超过时 ``capped=True``
        如实上报，绝不静默少算。
        """
        if isinstance(texts, str):
            items: tuple[Any, ...] = (texts,)
        else:
            items = tuple(texts or ())
        cap = max(0, int(max_texts))
        capped = len(items) > cap
        scanned = items[:cap]

        hit_words: dict[str, int] = {}
        hit_messages = 0
        for text in scanned:
            if not isinstance(text, str) or not text.strip():
                continue
            haystack = wn.fold(text, wn.DEFAULT_LEVEL if level is None else level, self._table())
            if not haystack:
                continue
            try:
                hits = await matcher(haystack)
            except Exception:
                hits = []
            if not hits:
                continue
            hit_messages += 1
            for word in hits:
                hit_words[word] = hit_words.get(word, 0) + 1
        return {
            "scanned": len(scanned),
            "capped": capped,
            "hit_messages": hit_messages,
            "hit_words": hit_words,
        }

    def stats(self) -> Mapping[str, Any]:
        level = self.level()
        return {
            "ready": self.ready,
            "version": self._version,
            "level": level,
            "level_label": wn.level_label(level),
            "variant_pairs": len(self._table()),
            "variant_error": self._variant_error,
            "fuzzy_skipped_long": self._fuzzy_skipped_long,
            "fuzzy_budget_hits": self._fuzzy_budget_hits,
            "cached_lists": len(self._cache),
            "max_cached_lists": self._max_cached,
            "evicted": self._evicted,
            "lists": {
                str(list_id): {
                    "words": cached[2].strict.size,
                    "nodes": cached[2].strict.nodes,
                    "version": cached[0],
                    "level": cached[1],
                }
                for list_id, cached in self._cache.items()
            },
        }
