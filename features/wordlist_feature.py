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
from core.context import MATERIAL_LOCAL_CHECK_INCOMPLETE
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import AttachmentKind
from core.preempt import PreemptStage
from core.regex_rules import RegexBudget
from core.rules.wordlist import WordListRule
from core.stages import StageResult
from infra.storage_user_assets import ASSET_ZH_VARIANTS
from features.wordlist_detectors import (
    builtin_ocr_required,
    match_wordlist_definitions,
    regex_ocr_required,
)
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
    """统一本地规则阶段。

    一次加载该群生效的关键词词表、自定义正则规则组和系统内置规则，并共享
    同一次图片 OCR。三类命中统一写入 ``wl_hits``，后续规则与处置链路不分叉。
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
        regex_matcher: Any = None,
        regex_list_defs: ListsProvider | None = None,
        builtin_rule_defs: ListsProvider | None = None,
    ) -> None:
        self._matcher = matcher
        self._list_defs = list_defs
        self._ocr = ocr
        self._media = media
        self._store = store
        self._settings = settings
        self._regex_matcher = regex_matcher
        self._regex_list_defs = regex_list_defs
        self._builtin_rule_defs = builtin_rule_defs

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
        group_ref = str(getattr(context.envelope, "group_ref", "") or "")
        notes: list[str] = []
        word_defs: list[dict] = []
        regex_defs: list[dict] = []
        builtin_defs: list[dict] = []

        if self._list_defs is not None and self._matcher is not None:
            try:
                word_defs = list(await self._list_defs(group_ref) or ())
            except Exception as exc:
                notes.append(f"wordlist:lists_failed:{type(exc).__name__}")
        elif self._list_defs is None:
            notes.append("wordlist:no_lists_source")

        if self._regex_list_defs is not None:
            try:
                regex_defs = list(await self._regex_list_defs(group_ref) or ())
            except Exception as exc:
                notes.append(f"regex:lists_failed:{type(exc).__name__}")
        regex_unavailable = bool(regex_defs and self._regex_matcher is None)
        if regex_unavailable:
            notes.append("regex:no_matcher")

        if self._builtin_rule_defs is not None:
            try:
                builtin_defs = list(await self._builtin_rule_defs(group_ref) or ())
            except Exception as exc:
                notes.append(f"builtin:lists_failed:{type(exc).__name__}")

        definitions = [*word_defs, *regex_defs, *builtin_defs]
        if not definitions:
            return self._empty(context, "wordlist:no_effective_lists", notes)

        subject = str(context.materials.get("audit_text") or context.envelope.text or "")
        body_text = str(context.envelope.text or "")
        hit_items: list[dict] = []
        regex_budget = RegexBudget()
        regex_diagnostics: list[str] = []
        regex_incomplete = False
        if subject.strip() or body_text.strip():
            try:
                hit_items = await match_wordlist_definitions(
                    self._matcher,
                    definitions,
                    subject,
                    detector_text=body_text,
                    regex_matcher=self._regex_matcher,
                    regex_budget=regex_budget,
                    diagnostics=regex_diagnostics,
                )
            except Exception as exc:
                return self._empty(context, f"wordlist:match_failed:{type(exc).__name__}", notes)
            notes.extend(regex_diagnostics)
            regex_incomplete = _regex_diags_incomplete(regex_diagnostics)

        ocr_done = ocr_skipped = 0
        ocr_complete = True
        fetched_images: list[tuple[str, bytes]] = []
        ocr_defs = [d for d in definitions if bool(d.get("ocr_image_text"))]
        local_ocr_required = bool(
            builtin_ocr_required(builtin_defs) or regex_ocr_required(regex_defs)
        )
        image_count = sum(
            1 for a in context.envelope.attachments
            if a.kind == AttachmentKind.IMAGE
        )
        if not subject.strip() and not body_text.strip() and not ocr_defs:
            return self._empty(context, "wordlist:empty_text", notes)
        if ocr_defs and not self._setting_bool(keys.ADV_OCR_ENABLE, True):
            notes.append("wordlist:ocr:disabled")
            if local_ocr_required and image_count:
                ocr_complete = False
        elif ocr_defs and self._ocr is not None:
            try:
                (
                    ocr_hits, ocr_notes, ocr_done, ocr_skipped,
                    ocr_complete, fetched_images,
                ) = await self._match_ocr(
                    context, ocr_defs,
                    regex_budget=regex_budget,
                    regex_diagnostics=regex_diagnostics,
                )
                notes.extend(ocr_notes)
                hit_items = _merge_hit_items(hit_items, ocr_hits)
                regex_incomplete = regex_incomplete or _regex_diags_incomplete(regex_diagnostics)
            except Exception as exc:
                notes.append(f"wordlist:ocr_failed:{type(exc).__name__}")
                if local_ocr_required:
                    ocr_complete = False
        elif ocr_defs:
            notes.append("wordlist:ocr:no_service")
            if local_ocr_required and image_count:
                ocr_complete = False

        materials = dict(context.materials)
        if fetched_images:
            self._record_ocr_image_materials(
                materials, context.envelope, fetched_images
            )
        if (local_ocr_required and not ocr_complete) or regex_incomplete or regex_unavailable:
            materials[MATERIAL_LOCAL_CHECK_INCOMPLETE] = True
        materials[MATERIAL_WL_HITS] = list(hit_items)
        materials[MATERIAL_WL_HITS_TOTAL] = len(hit_items)
        materials[MATERIAL_OCR_DONE] = int(ocr_done)
        materials[MATERIAL_OCR_SKIPPED] = int(ocr_skipped)
        updated = context.evolve(materials=materials)
        for item in hit_items:
            count = item.get("hit_count")
            if count is None:
                count = len(item.get("hits") or ())
            if str(item.get("hit_type") or "wordlist") == "wordlist":
                updated = updated.note(
                    f"wordlist:list:{int(item.get('list_id') or 0)}:{int(count)}"
                )
            else:
                updated = updated.note(
                    f"local:hit:{str(item.get('hit_key') or 'unknown')}:{int(count)}"
                )
        for note in notes:
            updated = updated.note(note)
        return StageResult.cont(updated)

    async def _match_ocr(
        self,
        context: Any,
        ocr_defs: list[dict],
        *,
        regex_budget: RegexBudget | None = None,
        regex_diagnostics: list[str] | None = None,
    ) -> tuple[list[dict], list[str], int, int, bool, list[tuple[str, bytes]]]:
        """对图片做一次 OCR，并让三类本地规则共享识别文本。"""
        notes: list[str] = []
        envelope = context.envelope
        all_images = [a for a in envelope.attachments if a.kind == AttachmentKind.IMAGE]
        attachments = [a for a in all_images if str(getattr(a, "url", "") or "")]
        complete = len(attachments) == len(all_images)
        limit = self._setting_int(keys.ADV_OCR_MAX_IMAGES, 0)
        if limit > 0 and len(attachments) > limit:
            notes.append(f"wordlist:ocr:image_cap:{len(attachments) - limit}")
            attachments = attachments[:limit]
            complete = False
        if not attachments:
            return [], notes, 0, 0, complete, []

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
                        complete = False
                        notes.append(f"wordlist:ocr:fetch:{getattr(result, 'code', 'failed')}")
                except Exception as exc:
                    failures += 1
                    complete = False
                    notes.append(f"wordlist:ocr:fetch_exc:{type(exc).__name__}")
            elif data is None:
                failures += 1
                complete = False
            if data:
                fetched.append((url, data))

        if len(fetched) < len(attachments):
            complete = False
        if not fetched:
            if failures:
                notes.append(f"wordlist:ocr:fetch_failed:{failures}")
            return [], notes, 0, failures, False, []

        results = await self._ocr.recognize(
            fetched, group_ref=str(getattr(envelope, "group_ref", "") or "")
        )
        if len(results) < len(fetched):
            complete = False
        ocr_hits: list[dict] = []
        done = 0
        for image_index, ((url, data), result) in enumerate(zip(fetched, results)):
            status = str(result.get("status") or "error")
            if status == "ok":
                done += 1
            else:
                complete = False
                notes.append(f"wordlist:ocr:{status}")
            if bool(result.get("truncated")):
                complete = False
            text = str(result.get("text") or "").strip()
            found: list[Any] = []
            per_text_diag: list[str] = []
            if text and status == "ok":
                try:
                    found = list(await match_wordlist_definitions(
                        self._matcher,
                        ocr_defs,
                        text,
                        detector_text=text,
                        regex_matcher=self._regex_matcher,
                        regex_budget=regex_budget,
                        diagnostics=per_text_diag,
                    ))
                    if regex_diagnostics is not None:
                        regex_diagnostics.extend(per_text_diag)
                    if _regex_diags_incomplete(per_text_diag):
                        complete = False
                        notes.extend(per_text_diag)
                except Exception as exc:
                    complete = False
                    notes.append(f"wordlist:ocr:match_failed:{type(exc).__name__}")
            matched_ids = sorted({
                int(item.get("list_id") or 0) for item in found
                if isinstance(item, Mapping)
                and str(item.get("hit_type") or "wordlist") == "wordlist"
                and int(item.get("list_id") or 0) > 0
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
        return ocr_hits, notes, done, failures, complete, fetched

    @staticmethod
    def _record_ocr_image_materials(
        materials: dict[str, Any],
        envelope: Any,
        fetched: list[tuple[str, bytes]],
    ) -> None:
        """OCR 取到的图片字节回填给图片去重阶段，保持原始图片顺序。"""
        image_urls = [
            str(getattr(item, "url", "") or "")
            for item in envelope.attachments
            if item.kind == AttachmentKind.IMAGE and getattr(item, "url", "")
        ]
        if not image_urls or not fetched:
            return
        previous_bytes = tuple(materials.get("image_bytes") or ())
        previous_hashes = tuple(materials.get("image_hashes") or ())
        previous_phashes = tuple(materials.get("image_phash") or ())
        by_url = {
            str(url): bytes(data)
            for url, data in previous_bytes
            if url and data
        }
        hash_by_url = {
            str(url): str(previous_hashes[index])
            for index, (url, _data) in enumerate(previous_bytes)
            if index < len(previous_hashes) and url
        }
        phash_by_url = {
            str(url): str(previous_phashes[index])
            for index, (url, _data) in enumerate(previous_bytes)
            if index < len(previous_phashes) and url
        }
        for url, data in fetched:
            key = str(url)
            by_url[key] = bytes(data)
            hash_by_url.setdefault(key, hashlib.sha256(bytes(data)).hexdigest())
        if not all(url in by_url for url in image_urls):
            return
        materials["image_bytes"] = tuple((url, by_url[url]) for url in image_urls)
        materials["image_hashes"] = tuple(
            hash_by_url.get(url) or hashlib.sha256(by_url[url]).hexdigest()
            for url in image_urls
        )
        materials["image_phash"] = tuple(phash_by_url.get(url, "") for url in image_urls)
        if not materials.get("image_slots"):
            materials["image_slots"] = len(image_urls)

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
    def _empty(
        context: Any, note: str, extra_notes: list[str] | tuple[str, ...] = ()
    ) -> StageResult:
        materials = dict(context.materials)
        materials[MATERIAL_WL_HITS] = []
        materials[MATERIAL_WL_HITS_TOTAL] = 0
        updated = context.evolve(materials=materials).note(note)
        for extra in extra_notes:
            if extra and extra != note:
                updated = updated.note(extra)
        return StageResult.cont(updated)

def _regex_diags_incomplete(diagnostics: list[str]) -> bool:
    return any(
        d.startswith("regex:timeout:")
        or d.startswith("regex:error:")
        or d.startswith("regex:invalid:")
        or ":budget_exhausted:" in d
        for d in diagnostics
    )


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def _merge_hit_items(base: list[dict], extra: list[dict]) -> list[dict]:
    """按 list_id 合并普通文字命中与 OCR 命中；同一张表只保留一项。

    OCR 命中项带 ``ocr=True``；同一张表同时被文字和 OCR 命中时保留文字项的
    其余字段，并合并命中词、标记 OCR 来源。这样后续 ``wordlist_summary`` /
    处置动作不会重复执行。
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    for item in list(base) + list(extra):
        if not isinstance(item, Mapping):
            continue
        try:
            list_id = int(item.get("list_id") or 0)
        except (TypeError, ValueError):
            list_id = 0
        key = str(item.get("hit_key") or (f"wordlist:{list_id}" if list_id > 0 else ""))
        if not key:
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
        if current.get("detector_type"):
            current["hit_count"] = int(current.get("hit_count") or 0) + int(
                item.get("hit_count") or 0
            )
        if not current.get("public_category") and item.get("public_category"):
            current["public_category"] = item.get("public_category")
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
        ctx.warn("关键词词表服务不可用：自定义正则与系统内置规则仍继续装配")
    store = ctx.service("store")
    list_defs = getattr(store, "defs_for_group", None) if store is not None else None
    if matcher is not None and not callable(list_defs):
        ctx.warn("存储不支持 defs_for_group，关键词词表将无法取到生效词表")
    regex_matcher = ctx.service("regex_rules")
    builtin_service = ctx.service("builtin_rules")
    regex_defs = getattr(store, "regex_lists_for_group", None) if store is not None else None
    builtin_defs = getattr(builtin_service, "definitions_for_group", None)
    # 插在采集之后、判定之前（与图片哈希同层）
    ctx.add_stage(
        WordlistStage(
            matcher,
            list_defs,
            ocr=ctx.service("ocr"),
            media=ctx.service("media"),
            store=store,
            settings=ctx.service("settings"),
            regex_matcher=regex_matcher,
            regex_list_defs=regex_defs,
            builtin_rule_defs=builtin_defs,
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
    description="本地文字规则：关键词、自定义正则与系统内置规则统一产出命中项",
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
