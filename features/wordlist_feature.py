"""词表功能 —— 按**词表实体**匹配，产出 ``wl_hits``（新词表系统，v0.64.0）。

职责（唯一依据：``deliverables/词表系统设计-v0.64.0-2026-10-13.md`` §13.1）
-------------------------------------------------------------------------
本阶段插在**采集之后、判定之前**，做一件事：

1. 从数据层取**该群此刻生效的词表**（``store.defs_for_group``，§2 闸门 5/6）；
2. 用送审文本对每份表匹配（:meth:`infra.wordlist.WordMatcher.match_lists`）；
3. 把"命中的那些表"写进 ``materials["wl_hits"]`` / ``materials["wl_hits_total"]``。

本阶段只收集命中表、动作以及用于记录的命中词。判定阶段确认违规并跳过模型，
决策阶段将文字、OCR 和图片黑名单的命中动作合并。

失败与截断一律**可见**
------------------------
* 取词表清单失败 ⇒ note ``wordlist:lists_failed:<类型>``，**不阻断审核**；
* 本群没有生效词表 ⇒ note ``wordlist:no_effective_lists``（如实说明"没在管"）；
* 每命中一份表 ⇒ note ``wordlist:list:<list_id>:<n>``。

新模型下"每份词表长什么样"都自带（后果/严重度/生效范围），**不需要全局键**；
★ 但 2026-10-19（v0.66.6）起匹配**档位**是全局的，它消费 3 个高级键
（见 :data:`WORDLIST_CONFIG_KEYS`）—— 之前写"不消费任何全局键"已经不再成立，
所以改成如实登记：不登记的话，契约测试就看不到这三种键被谁用着。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from core import review_defaults as defaults
from core import keys, zh_variants
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import AttachmentKind
from core.preempt import PreemptStage
from core.rules.wordlist import WordListRule
from core.stages import StageResult
from infra.storage_user_assets import ASSET_ZH_VARIANTS
from infra.wordlist import WordMatcher

_log = get_logger()

#: 本功能消费的全局配置键（v0.66.6 起）：匹配档位 + 额外通道的两道上限。
WORDLIST_CONFIG_KEYS: tuple[str, ...] = (
    keys.ADV_WORDLIST_MATCH_LEVEL,
    keys.ADV_WORDLIST_FUZZY_MAX_CHARS,
    keys.ADV_WORDLIST_FUZZY_BUDGET_MS,
)

#: 材料键（设计 §13.1 冻结）。
MATERIAL_WL_HITS = "wl_hits"
MATERIAL_WL_HITS_TOTAL = "wl_hits_total"
#: v0.71.0：本次实际执行 OCR 的图片数/失败数（只供诊断，不进模型）。
MATERIAL_OCR_DONE = "ocr_done"
MATERIAL_OCR_SKIPPED = "ocr_skipped"

#: 取"某群生效词表"的查询签名：``(group_ref) -> list[dict]``。
ListsProvider = Callable[[str], Awaitable[list[dict]]]


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("wordlist", _build_wordlist)


def _build_wordlist(services: Mapping[str, Any]) -> WordMatcher:
    #: ``settings`` 让「匹配档位 / 长度上限 / 时间预算」三个旋钮立刻生效；
    #: ``data_dir`` 用来读可选的 ``zh_variants.txt``（繁简表漏字时补）。
    #: 两者都允许为 ``None``（测试里 ``WordMatcher(store)`` 就是这种情形）。
    return WordMatcher(
        services.get("store"),
        settings=services.get("settings"),
        data_dir=services.get("data_dir"),
    )


# ---------------------------------------------------------------------------
# 阶段
# ---------------------------------------------------------------------------


class WordlistStage:
    """词表匹配阶段 —— 插在采集之后、判定之前。

    Args:
        matcher: :class:`infra.wordlist.WordMatcher`。
        list_defs: 取"该群生效词表"的查询（装配时接 ``store.defs_for_group``）。
            可注入，既为解耦，也为能在测试里造一次"取清单失败"。
    """

    name = "wordlist"
    enabled_path = None

    def __init__(
        self,
        matcher: Any = None,
        list_defs: ListsProvider | None = None,
        *,
        ocr: Any = None,
        media: Any = None,
        store: Any = None,
        settings: Any = None,
    ) -> None:
        self._matcher = matcher
        self._list_defs = list_defs
        self._ocr = ocr
        self._media = media
        self._store = store
        self._settings = settings

    def timeout_budget(self, context: Any) -> float:
        """为可能串行的 OCR 留出每张图片的下载和识别时间。"""
        if self._ocr is None or not self._setting_bool(keys.ADV_OCR_ENABLE, True):
            return 10.0
        urls = [a.url for a in context.envelope.attachments
                if a.kind == AttachmentKind.IMAGE and a.url]
        limit = self._setting_int(keys.ADV_OCR_MAX_IMAGES, 0)
        if limit > 0:
            urls = urls[:limit]
        cached = {url for url, data in context.materials.get("image_bytes", ()) if data}
        missing = sum(url not in cached for url in urls)
        timeout = 15.0
        if self._settings is not None:
            timeout = self._settings.get_float(keys.ADV_OCR_TIMEOUT_SECONDS, timeout, minimum=1.0)
        return 10.0 + missing * context.policy.image_timeout + len(urls) * timeout

    async def run(self, context: Any) -> StageResult:
        matcher = self._matcher
        if matcher is None:
            return self._empty(context, "wordlist:no_matcher")
        provider = self._list_defs
        if provider is None:
            return self._empty(context, "wordlist:no_lists_source")

        group_ref = str(getattr(context.envelope, "group_ref", "") or "")
        try:
            definitions = await provider(group_ref)
        except Exception as exc:
            # 取清单失败**不阻断审核**，但必须留痕（否则"词表没在管"查不出来）。
            return self._empty(context, f"wordlist:lists_failed:{type(exc).__name__}")
        if not definitions:
            # 本群没有生效词表（闸门 5/6 全不过）—— 如实说明"没在管"。
            return self._empty(context, "wordlist:no_effective_lists")

        subject = str(context.materials.get("audit_text") or context.envelope.text or "")
        hit_items: list[dict] = []
        if subject.strip():
            try:
                hit_items = list(await matcher.match_lists(subject, lists=definitions))
            except Exception as exc:
                # match_lists 自身"永不抛异常"；这里是最后一道兜底，仍要留痕。
                return self._empty(context, f"wordlist:match_failed:{type(exc).__name__}")

        notes: list[str] = []
        ocr_done = ocr_skipped = 0
        ocr_defs = [d for d in definitions if bool(d.get("ocr_image_text"))]
        if not subject.strip() and not ocr_defs:
            #: 没有文字可匹配、也没有勾选 OCR 表：如实说“空”，保持原行为。
            return self._empty(context, "wordlist:empty_text")
        if ocr_defs and not self._setting_bool(keys.ADV_OCR_ENABLE, True):
            notes.append("wordlist:ocr:disabled")
        elif ocr_defs and self._ocr is not None:
            try:
                ocr_hits, notes, ocr_done, ocr_skipped = await self._match_ocr(
                    context, matcher, ocr_defs
                )
                hit_items = _merge_hit_items(hit_items, ocr_hits)
            except Exception as exc:
                #: OCR 失败**不阻断**文字词表匹配；但必须可见（不静默当未命中）。
                notes.append(f"wordlist:ocr_failed:{type(exc).__name__}")
        elif ocr_defs:
            notes.append("wordlist:ocr:no_service")

        materials = dict(context.materials)
        materials[MATERIAL_WL_HITS] = list(hit_items)
        materials[MATERIAL_WL_HITS_TOTAL] = len(hit_items)
        materials[MATERIAL_OCR_DONE] = int(ocr_done)
        materials[MATERIAL_OCR_SKIPPED] = int(ocr_skipped)
        updated = context.evolve(materials=materials)
        for item in hit_items:
            updated = updated.note(
                f"wordlist:list:{int(item.get('list_id') or 0)}:{len(item.get('hits') or ())}"
            )
        for note in notes:
            updated = updated.note(note)
        return StageResult.cont(updated)

    async def _match_ocr(
        self, context: Any, matcher: Any, ocr_defs: list[dict]
    ) -> tuple[list[dict], list[str], int, int]:
        """对图片做 OCR，只匹配 ``ocr_defs``，并把结果写 ``ocr_results``。

        Returns:
            ``(ocr_hits, notes, done, skipped)``；OCR 文本不写回 audit_text。
        """
        notes: list[str] = []
        envelope = context.envelope
        attachments = [
            a for a in envelope.attachments
            if a.kind == AttachmentKind.IMAGE and str(getattr(a, "url", "") or "")
        ]
        limit = self._setting_int(keys.ADV_OCR_MAX_IMAGES, 0)
        if limit > 0 and len(attachments) > limit:
            notes.append(f"wordlist:ocr:image_cap:{len(attachments) - limit}")
            attachments = attachments[:limit]
        if not attachments:
            return [], notes, 0, 0

        existing = {
            str(url): bytes(data)
            for url, data in (context.materials.get("image_bytes") or ())
            if url and data
        }
        fetched: list[tuple[str, bytes]] = []
        failures = 0
        for attachment in attachments:
            url = str(getattr(attachment, "url", "") or "")
            data = existing.get(url)
            if data is None and self._media is not None:
                try:
                    result = await self._media.fetch(
                        url,
                        max_bytes=int(getattr(context.policy, "image_max_bytes", defaults.IMAGE_MB * 1024 * 1024)),
                        timeout=float(getattr(context.policy, "image_timeout", 10.0)),
                    )
                    if getattr(result, "ok", False):
                        data = bytes(result.data)
                    else:
                        failures += 1
                        notes.append(
                            f"wordlist:ocr:fetch:{getattr(result, 'code', 'failed')}"
                        )
                except Exception as exc:
                    failures += 1
                    notes.append(f"wordlist:ocr:fetch_exc:{type(exc).__name__}")
            if data:
                fetched.append((url, data))

        if not fetched:
            if failures:
                notes.append(f"wordlist:ocr:fetch_failed:{failures}")
            return [], notes, 0, failures

        results = await self._ocr.recognize(
            fetched, group_ref=str(getattr(envelope, "group_ref", "") or "")
        )
        ocr_hits: list[dict] = []
        done = 0
        for image_index, ((url, data), result) in enumerate(zip(fetched, results)):
            status = str(result.get("status") or "error")
            if status == "ok":
                done += 1
            if status != "ok":
                notes.append(f"wordlist:ocr:{status}")
            text = str(result.get("text") or "").strip()
            found: list[Any] = []
            if text and status == "ok":
                try:
                    found = list(await matcher.match_lists(text, lists=ocr_defs))
                except Exception as exc:
                    notes.append(f"wordlist:ocr:match_failed:{type(exc).__name__}")
            matched_ids = sorted({
                int(item.get("list_id") or 0) for item in found
                if isinstance(item, Mapping) and int(item.get("list_id") or 0) > 0
            })
            rid = 0
            if self._store is not None and self._setting_bool(keys.ADV_OCR_STORE_TEXT, True):
                try:
                    rid = int(await self._store.add_ocr_result(
                        ts=float(getattr(context, "now", 0.0) or 0.0),
                        group_ref=str(getattr(envelope, "group_ref", "") or ""),
                        sender_ref=str(getattr(envelope, "sender_ref", "") or ""),
                        platform=str(getattr(envelope, "platform", "") or ""),
                        message_id=str(getattr(envelope, "message_id", "") or ""),
                        image_index=image_index,
                        image_sha256=hashlib.sha256(data).hexdigest(),
                        engine=str(result.get("engine") or ""),
                        engine_version=str(result.get("engine_version") or ""),
                        profile=str(result.get("profile") or ""),
                        status=status,
                        text=str(result.get("text") or ""),
                        confidence=result.get("confidence"),
                        elapsed_ms=int(result.get("elapsed_ms") or 0),
                        matched_list_ids=matched_ids,
                        detail=str(result.get("detail") or ""),
                    ) or 0)
                except Exception as exc:
                    notes.append(f"wordlist:ocr:store_failed:{type(exc).__name__}")
            for item in found:
                if not isinstance(item, Mapping):
                    continue
                hit = dict(item)
                hit["ocr"] = True
                if rid:
                    hit["ocr_result_id"] = rid
                ocr_hits.append(hit)
        if failures:
            notes.append(f"wordlist:ocr:fetch_failed:{failures}")
        return ocr_hits, notes, done, failures

    def _setting_int(self, key: str, default: int) -> int:
        if self._settings is None:
            return int(default)
        try:
            return int(self._settings.get_int(key, default))
        except Exception:
            return int(default)

    def _setting_bool(self, key: str, default: bool) -> bool:
        if self._settings is None:
            return bool(default)
        try:
            return bool(self._settings.get_bool(key, default))
        except Exception:
            return bool(default)

    @staticmethod
    def _empty(context: Any, note: str) -> StageResult:
        """未做匹配时的统一返回：**两个材料键仍写成空**，好让消费方无条件读取。"""
        materials = dict(context.materials)
        materials[MATERIAL_WL_HITS] = []
        materials[MATERIAL_WL_HITS_TOTAL] = 0
        return StageResult.cont(context.evolve(materials=materials).note(note))


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def _merge_hit_items(base: list[dict], extra: list[dict]) -> list[dict]:
    """按 list_id 合并普通文字命中与 OCR 命中；同一张表只保留一项。

    OCR 命中项带 ``ocr=True``；同一张表同时被文字和 OCR 命中时保留文字项的
    其余字段，并合并命中词、标记 OCR 来源。这样后续 ``wordlist_summary`` /
    处置动作不会重复执行。
    """
    merged: dict[int, dict] = {}
    order: list[int] = []
    for item in list(base) + list(extra):
        if not isinstance(item, Mapping):
            continue
        try:
            key = int(item.get("list_id") or 0)
        except (TypeError, ValueError):
            key = 0
        if key <= 0:
            continue
        if key not in merged:
            merged[key] = dict(item)
            order.append(key)
            continue
        current = merged[key]
        words: list[str] = []
        for source in (current.get("hits"), item.get("hits")):
            for word in source or ():
                if word not in words:
                    words.append(word)
        current["hits"] = words[:5]
        if item.get("ocr"):
            current["ocr"] = True
        if not current.get("ocr_result_id") and item.get("ocr_result_id"):
            current["ocr_result_id"] = item.get("ocr_result_id")
    return [merged[key] for key in order]


async def _load_user_variants(services: Mapping[str, Any]) -> None:
    """把用户繁简补充表接上：**DB 唯一**；首次从旧 ``data/zh_variants.txt`` 迁入。

    v0.69.0 之前该表只能放在插件目录的文本文件里（升级会丢、面板也没有入口）。
    这里做一次性迁移：DB 没有该资产且旧文件存在 ⇒ 原文写进 DB（非法行也原样存，
    交给面板逐行报错修正），旧文件保留但**不再读取**。之后运行时只认 DB。
    """
    store = services.get("store")
    matcher = services.get("wordlist")
    if store is None or matcher is None:
        return

    text: str | None = None
    getter = getattr(store, "get_user_asset", None)
    if callable(getter):
        try:
            text = await getter(ASSET_ZH_VARIANTS)
        except Exception as exc:  # noqa: BLE001 - 读不到不阻塞启动
            _log.warning("[N-Guard] 读取繁简补充表（DB）失败：%s", exc)

    if text is None:
        data_dir = services.get("data_dir")
        legacy = Path(str(data_dir)) / zh_variants.USER_FILE if data_dir else None
        if legacy is not None and legacy.is_file():
            try:
                raw = legacy.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raw = None
                _log.warning(
                    "[N-Guard] 旧繁简补充表 %s 读取失败（保留文件但不迁移）：%s",
                    legacy, exc,
                )
            if raw is not None:
                table, errors, ignored = zh_variants.parse_lines(raw)
                saver = getattr(store, "save_user_asset", None)
                if callable(saver) and await saver(ASSET_ZH_VARIANTS, raw):
                    text = raw
                    _log.info(
                        "[N-Guard] 繁简补充表已从旧文件迁入数据库：%d 组合法 / 忽略 %d 行 / 非法 %d 行；"
                        "旧文件保留但不再读取（面板 → 设置 →「繁简补充表」可编辑）",
                        len(table), ignored, len(errors),
                    )

    if text is not None and hasattr(matcher, "set_extra_text"):
        matcher.set_extra_text(text)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*WORDLIST_CONFIG_KEYS)
    ctx.add_rule(WordListRule())
    #: v0.69.0：繁简补充表（DB user_assets）在存储就绪后注入匹配器，并做旧文件一次性迁移。
    ctx.on_startup("user_variants", _load_user_variants)

    matcher = ctx.service("wordlist")
    if matcher is None:
        ctx.warn("词表服务不可用，词表匹配阶段已跳过")
        return
    store = ctx.service("store")
    list_defs = getattr(store, "defs_for_group", None) if store is not None else None
    if not callable(list_defs):
        # 存储不支持"按群取生效词表" —— 装配期就可见，而不是运行时静默不匹配。
        ctx.warn("存储不支持 defs_for_group，词表阶段将无法取到生效词表")
    # 插在采集之后、判定之前（与图片哈希同层）
    ctx.add_stage(
        WordlistStage(
            matcher,
            list_defs,
            ocr=ctx.service("ocr"),
            media=ctx.service("media"),
            store=store,
            settings=ctx.service("settings"),
        ),
        # 复用已经取到的图片字节，OCR 命中也必须先于图片复读缓存判断。
        after="image_hash" if any(s.name == "image_hash" for s in ctx.stages) else "collect",
    )

    # 抢先（先撤再审，规格 §12.3 ②）—— **必须挂在 judge 之前**：
    # 它就是"判定之前先把处置做了"，锚点写死 judge 才不会因为别的功能插阶段而漂移。
    # 用 before="judge" 而不是 after="collect"：after="collect" 会和其它功能
    # （上下文/图片/存档/截断）撞同一个锚点、顺序交给注册顺序决定（见 core/features.py
    # 的"同锚点平局规则"）—— 而抢先必须跑在它们**之后**（图片字节要先下载好，
    # 撤回了平台可能就取不到附件了）。
    mute_guard = ctx.service("mute_guard")
    if mute_guard is None:
        # 取不到时**如实 warn**（不要静默）——否则抢先阶段会自造一份防抖，
        # 与 ActStage 的那份形成"两个真相"（同一成员可能被重复禁言）。
        ctx.warn("mute_guard 服务不可用：抢先阶段将单独持有一份防抖（可能重复禁言）")
    ctx.add_stage(
        PreemptStage(
            lambda: tuple(ctx.actions),
            store=store,
            mute_guard=mute_guard,
        ),
        before="judge",
    )


WORDLIST_FEATURE = FeatureSpec(
    name="wordlist",
    provide=provide,
    install=install,
    description="词表：按群取生效词表并匹配，产出 wl_hits（命中词表）供规则与决策消费",
)


__all__ = [
    "MATERIAL_WL_HITS",
    "MATERIAL_WL_HITS_TOTAL",
    "WORDLIST_CONFIG_KEYS",
    "WORDLIST_FEATURE",
    "WordlistStage",
    "install",
    "provide",
]
