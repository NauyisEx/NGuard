"""图片黑名单匹配和视觉送审。

黑名单和模型共享取图结果，分别遵循各自的启用开关和处理上限。

三段职责
--------
1. ``media`` 服务：取素材字节（stdlib urllib + 限读，见 ``infra/media.py``）；
2. ``image_blacklist`` 服务：黑名单读写（落 SQLite，见 ``infra/imagecache.py``）；
3. ``ImageHashStage``：在采集之后算指纹，写进 ``materials["image_hashes"]``
   与 ``materials["image_phash"]``（**同序对齐**）。

规则 ``ImageBlacklistRule`` 是**核心**里的一条普通规则（``core/rules/``），
本功能只负责把它挂上去。

两个指纹、两条轨（2026-10-04 补齐第二轨）
----------------------------------------
* ``sha256(字节)`` —— 精确，**平台只要转一次码就失效**；
* **感知指纹 pHash** —— 不要求字节一致，只要求"看起来是同一张"，
  因此"同一张图换账号上传 / 被平台重新编码"也能命中。

实测（脚本见 ``_phash_lab/phash_realworld_calibration.py``，400 张真实群图片）：
同一张图重新编码后距离 ≤10 位，而 79,800 个配对里**不同图**最小差 106 位 ——
取阈值 16 时两边都很宽。取值依据与完整边界见 ``infra/perceptual.py``。

已知限制（如实告知，不粉饰）
----------------------------
1. **裁边 / 二次构图不覆盖**：DCT 类感知哈希在画面平移下中频系数会成片变号，
   实测裁掉 2% 边框就能让距离飙到 34–98。调大阈值救不回来，只会开始误判。
2. **低信息量图（纯色块、大片纯色 + 矩形）不做感知比对**：这类图丢掉直流分量后
   几乎没有可比信息，"同图不同转码"能差 60+ 位，而两张**不同**的纯色图只差十几位 ——
   阈值取任何值都无法同时成立。会被自动退回精确匹配，并**留痕**（不静默）。
3. **平台若做了裁剪 / 加边框，黑名单会漏**；六十年后也还是会漏 —— 这是算法的固有边界。
4. 运营侧含义：拉黑/去重的有效期受平台转码策略影响，但感知指纹已把
   "转码导致失效"这一大类覆盖掉了。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from core import review_defaults as defaults
from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import AttachmentKind
from core.rules.image_blacklist import ImageBlacklistRule
from core.stages import StageResult
from infra.imagecache import DEFAULT_MIN_PREFIX, ImageBlacklist
from infra import perceptual
from features.recent_images import remember_recent_image
from infra.media import (
    MB,
    UrlMediaFetcher,
    normalize_image_bytes,
    sha256_hex,
    to_data_uri,
)
from infra.media_local import local_roots_for

_log = get_logger()

#: 单条消息最多对几张图算哈希。图片是低频但可能批量发的，需要上限。
DEFAULT_MAX_IMAGES = defaults.HASH_IMAGES

IMAGE_CONFIG_KEYS: tuple[str, ...] = (
    keys.IMAGE_BLACKLIST_ENABLE,
    keys.IMAGE_PHASH_ENABLE,
    keys.IMAGE_HASH_MAX,
    keys.ADV_IMAGE_MAX_MB,
    keys.ADV_IMAGE_TIMEOUT_SECONDS,
    keys.ADV_IMAGE_BLACKLIST_MIN_PREFIX,
    keys.ADV_IMAGE_PHASH_MAX_DISTANCE,
    keys.ADV_SEVERITY_IMAGE_BLACK,
)


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("media", _build_media)
    ctx.provide("image_blacklist", _build_blacklist)


def _build_media(services: Mapping[str, Any]) -> UrlMediaFetcher:
    # 允许读取的本地根目录 = AstrBot 自己的 data/temp（详见 infra/media_local.py）
    return UrlMediaFetcher(local_roots=local_roots_for(services.get("data_dir")))


def _build_blacklist(services: Mapping[str, Any]) -> ImageBlacklist:
    settings = services.get("settings")
    min_prefix = DEFAULT_MIN_PREFIX
    if settings is not None:
        #: 下限与 schema 的 `min: 8` **必须一致**：原先这里写 4，面板却只让填 ≥8 ——
        #: 门禁 ⓪k 报"面板下限 8、运行期其实接受 4"（不会出错，但口径两处各说一套）。
        min_prefix = settings.get_int(
            keys.ADV_IMAGE_BLACKLIST_MIN_PREFIX, DEFAULT_MIN_PREFIX, minimum=8)
    return ImageBlacklist(services.get("store"), min_prefix=min_prefix)


# ---------------------------------------------------------------------------
# 阶段
# ---------------------------------------------------------------------------


async def _blacklist_has_phash(context: Any) -> bool:
    """该群**是否存在带感知指纹的黑名单条目**。查不到时返回 ``True``（保守多算）。

    为什么要先问这一句：算感知指纹要真解码 + 3 次 DCT（实测 ~7ms/张）。
    库里一条带指纹的条目都没有时，算了也**一定匹配不上** —— 那是纯浪费
    （带图消息是常态，不该每条都白跑）。

    反过来，**任何异常路径都必须返回 ``True``**：宁可多算一次，
    也不能因为一次查询抖动就把感知比对整条关掉 —— 那就是一个静默失效。

    ★ 2026-10-22 真机缺陷：判据原先只看**旧单表** `image_blacklist`（`entries()`），
    而群内命令早已写进**新三表** ⇒ 永远判成"没有指纹" ⇒ 入站图片**根本不计算指纹**
    ⇒ 感知轨永远没有输入。用户看到的就是「同一张图，勾原图能拦、不勾就检测不到」。
    现在优先问服务层的 :meth:`ImageBlacklist.has_phash_entry`（它与匹配层同源），
    只有在服务没有这个方法时才退回旧判据。
    """
    extra = getattr(context, "extra", None)
    getter = getattr(extra, "get", None)
    blacklist = getter("image_blacklist") if callable(getter) else None
    envelope = getattr(context, "envelope", None)
    group_ref = str(getattr(envelope, "group_ref", "") or "")

    #: ① 与匹配层同源的判据（新版本服务都有）。
    prober = getattr(blacklist, "has_phash_entry", None)
    if callable(prober):
        try:
            return bool(await prober(group_ref))
        except Exception:  # noqa: BLE001 查不到 ⇒ 多算
            return True

    #: ② 老版本服务（没有上面那个方法）⇒ 退回旧单表判据，行为与升级前一致。
    lister = getattr(blacklist, "entries", None)
    if not callable(lister):
        # 服务没装配 → 阶段后面也没法匹配，交给规则去如实报"未装配"
        return True
    try:
        entries = list(await lister(group_ref=group_ref))
    except Exception:
        return True
    return any(str(e.get("phash") or "") for e in entries)


class ImageHashStage:
    """采图哈希 —— 插在采集之后、判定之前。

    三条纪律：

    1. **必须当场取字节**：平台给的附件 URL 有时效（``fileInfo.ttl``），
       排进"稍后异步处理"的队列会导致永远取不到；
    2. **必须限量**：张数上限 + 单张体积上限。URL 来自不可信来源，
       不设上限等于开放内存耗尽攻击面；
    3. **失败必须留痕**：取不到字节时记诊断，不静默 —— 否则
       "图片黑名单没生效"会变成一个查不出来的问题。
    """

    name = "image_hash"
    enabled_path = None

    def __init__(self, fetcher: Any = None) -> None:
        self._fetcher = fetcher

    @staticmethod
    def _limit(policy: Any) -> int:
        # 图片黑名单和视觉送审是两条独立通道，额外下载的图片可共享。
        hash_need = max(0, int(policy.image_hash_max)) if policy.image_blacklist_enable else 0
        checker = getattr(policy, "rule_enabled", None)
        enabled = checker("llm", True) if callable(checker) else getattr(policy, "llm_enabled", True)
        vision_need = max(0, int(getattr(policy, "vision_image_max", 0))) if enabled else 0
        return max(hash_need, vision_need)

    def timeout_budget(self, context: Any) -> float:
        """下载逐张进行，外层需容纳每张图的超时及指纹计算。"""
        count = sum(a.kind == AttachmentKind.IMAGE and bool(a.url)
                    for a in context.envelope.attachments)
        return 5.0 + min(count, self._limit(context.policy)) * (context.policy.image_timeout + 2.0)

    async def run(self, context: Any) -> StageResult:
        fetcher = self._fetcher
        if fetcher is None:
            return StageResult.cont(context.note("image:no_fetcher"))

        policy = context.policy
        images = [
            a for a in context.envelope.attachments if a.kind == AttachmentKind.IMAGE and a.url
        ]
        if not images:
            return StageResult.cont(context)
        limit = min(len(images), self._limit(policy))
        if not limit:
            materials = {**context.materials, "image_slots": context.materials.get("image_slots") or len(images)}
            return StageResult.cont(context.evolve(materials=materials))

        hashes: list[str] = []
        kept: list[tuple[str, bytes]] = []
        failures = 0
        skips = 0
        #: 感知指纹，与 ``hashes`` **逐位对齐**（同下标 = 同一张图）。
        #: 算不出 / 被判为不稳时该位是空串 —— 空串表示"这张只有精确哈希可用"。
        phashes: list[str] = []
        phash_unstable = 0
        phash_failed = 0

        # 感知哈希**只在真的可能用上时**才算：开关打开 **且** 该群存在带感知
        # 指纹的黑名单条目。少了后半个条件，等于给每条带图消息白跑 3 次 DCT
        # （实测 ~7ms/张，见 infra/perceptual.py）。
        want_phash = policy.image_blacklist_enable and bool(getattr(policy, "image_phash_enable", False))
        if want_phash and not await _blacklist_has_phash(context):
            want_phash = False
            phash_idle = True
        else:
            phash_idle = False

        #: v0.71.0：OCR 阶段可能先取过字节（它会在图片黑名单关闭时也取图）。
        #: 这里按 URL 复用，**绝不重复下载**；否则一条带图消息会下载两遍。
        cached_bytes = {
            str(url): bytes(data)
            for url, data in (context.materials.get("image_bytes") or ())
            if url and data
        }
        for attachment in images[:limit]:
            data = cached_bytes.get(str(attachment.url or ""))
            if data is None:
                try:
                    result = await fetcher.fetch(
                        attachment.url,
                        max_bytes=policy.image_max_bytes,
                        timeout=policy.image_timeout,
                    )
                except Exception as exc:
                    _log.warning("[N-Guard] 图片取字节异常：%s", type(exc).__name__)
                    failures += 1
                    continue
                if not getattr(result, "ok", False):
                    code = str(getattr(result, "code", "failed"))
                    # 只记分类码、不记 URL。⚠️ 必须是 INFO：原先是 DEBUG，而线上级别就是
                    # INFO —— 那样"图片没下下来"一个字都不会打（禁止的静默失效）。
                    _log.info("[N-Guard] 图片取字节未成功：%s（这张图不会送审，模型看不到它）", code)
                    if code in ("too_large", "bad_scheme"):
                        skips += 1
                    else:
                        failures += 1
                    continue
                data = bytes(result.data)
            hashes.append(sha256_hex(data))
            # 字节留着：后面归一化（缩放/转格式）要用它拼 data URI。
            # **绝不再下载第二遍** —— 那等于把流量翻倍。
            kept.append((attachment.url, data))
            # ⚠️ ``phashes`` 必须与 ``hashes`` **逐位对齐**（下面是同下标写入）。
            # 因此这里**不能**在不算感知指纹时 `continue` 跳过 append ——
            # 那会让两个列表错位，规则层按同下标取值就会把 A 图的指纹拿去比 B 图的哈希。
            # 不算的时候写空串，长度照样对齐。
            if not want_phash:
                phashes.append("")
                continue
            #: ★ v0.68.2：**丢线程池**。``analyze`` 要真解码 + 3 次 DCT，48MP 实测 ~0.7 秒
            #: （普通 1920×1440 也要 ~100ms），同步跑就是**卡住整个事件循环** ——
            #: 同群其它消息、心跳、面板请求全都跟着停。纯 CPU、无共享状态 ⇒ 适合 to_thread。
            probe, stability = await asyncio.to_thread(perceptual.analyze, data)
            usable = True
            if not probe:
                # 算不出（缺 PIL / 解码失败）→ 如实降级，**不静默**：
                # 这张图只按精确哈希比对。
                phash_failed += 1
                usable = False
            elif stability > perceptual.DEFAULT_MAX_UNSTABLE:
                # 指纹**不稳**（低信息量图，如大片纯色 + 矩形）→ 主动放弃感知比对。
                # 这类图的指纹在转码下能差 60+ 位、而两张不同的纯色图只差十几位，
                # 阈值取任何值都无法同时成立；给个假结论比不给更危险。
                phash_unstable += 1
                usable = False
                _log.info(
                    "[N-Guard] 该图感知指纹不稳（自洽性 %d > %d），已退回精确哈希比对："
                    "低信息量图片的相似判定不可靠",
                    stability,
                    perceptual.DEFAULT_MAX_UNSTABLE,
                )
            phashes.append(probe if usable else "")

        #: 记一条"最近带图消息"（只存指纹与时间），供「引用拉黑」尽力反查。
        #: 这里**不重复下载** —— 哈希上面已经算过，直接复用这一份。
        remember_recent_image(context, hashes, phashes)

        materials = dict(context.materials)
        materials["image_hashes"] = tuple(hashes)
        #: 与 ``image_hashes`` **同序对齐**；空串 = 这张只有精确哈希可用。
        materials["image_phash"] = tuple(phashes)
        materials["image_bytes"] = tuple(kept)
        materials["image_count"] = len(images)
        #: 本条消息**图片位**总数（含没下载的那些），披露句用它
        materials["image_slots"] = materials.get("image_slots") or len(images)
        materials["image_over_limit"] = len(images) - limit
        updated = context.evolve(materials=materials)

        if len(images) > limit:
            updated = updated.note(f"image:over_limit:{len(images)}>{limit}")
        if skips:
            updated = updated.note(f"image:skipped:{skips}")
        if failures:
            updated = updated.note(f"image:fetch_failed:{failures}")
        if hashes:
            # ⚠️ 带上**实际算出的哈希前缀**（前 12 位）。
            # 排查「图片黑名单为什么没命中」时，必须能拿到
            # **实际算出的那个哈希**去与库里那条对比——
            # 否则「没有条目」与「有条目但哈希不同」根本分不出来。
            _tails = ",".join(h[:12] for h in hashes[:3])
            updated = updated.note(f"image:hashed:{len(hashes)}:{_tails}")
        if phash_idle:
            # 开着开关但库里没有带感知指纹的条目 —— **必须留痕**，
            # 否则"我开了感知哈希怎么没反应"会变成又一个查不出来的静默失效。
            updated = updated.note("image:phash:idle_no_entry")
        if phash_unstable:
            updated = updated.note(f"image:phash:unstable:{phash_unstable}")
        if phash_failed:
            updated = updated.note(f"image:phash:failed:{phash_failed}")
        if any(phashes):
            _ptails = ",".join(p[:12] for p in phashes if p)[:48]
            updated = updated.note(f"image:phash:ok:{sum(1 for p in phashes if p)}:{_ptails}")
        return StageResult.cont(updated)


class VisionPrepareStage:
    """把图片准备成「能送给视觉模型」的样子：张数上限 → 归一化 → 体积预算 → 如实披露。

    四件事，全部照旧项目 ``astrbot_plugin_n_security`` 被真机验证过的做法：

    1. **张数上限**：只送前 ``vision_image_max`` 张，其余**如实告知模型**"未随附"；
    2. **归一化**（Pillow，可选增强）：动图取首帧 → 透明合白底 → 等比缩长边 → 统一转格式。
       已是"可送审格式"（``vision_supported_formats``）**则透传**，省一次有损压缩；
    3. **体积预算**：超预算先重编码，随后依序保留放得下的图片并披露缺图数量。
    4. 产出 ``materials["vision_images"]``（data URI 列表）与 ``materials["image_disclosure"]``。

    ⚠️ 三个关键取舍

    * **用 data URI 而不是平台 URL**：附件地址**有时效**（过了 ttl 就 404），
      而且我们可能已经把它重编码成新字节了 —— 这时只能把字节本身带上去。
    * **归一化失败不丢消息**：缺 Pillow / 解码失败 → **保留原字节**继续送审。
      "压不动"是降级，不是丢弃。
    * **少送几张必须说出来**：超限/超预算的图片会在提示词里如实披露，
      否则模型会以为"看到的就是全部"，判定结论就不可信了。
    """

    name = "vision_prepare"
    enabled_path = None

    def __init__(self, media: Any = None) -> None:
        self._media = media

    def timeout_budget(self, context: Any) -> float:
        count = min(len(context.materials.get("image_bytes") or ()),
                    max(0, int(context.policy.vision_image_max)))
        # 首次归一化和超预算时的二次压缩均在工作线程逐张进行。
        return 5.0 + count * 4.0

    async def run(self, context: Any) -> StageResult:
        policy = context.policy
        materials = dict(context.materials)
        checker = getattr(policy, "rule_enabled", None)
        try:
            llm_enabled = bool(checker("llm", True)) if callable(checker) else True
        except Exception:
            llm_enabled = True
        if materials.get("wl_hits"):
            return StageResult.cont(context.note("vision:skipped:wordlist"))
        if not llm_enabled:
            # 本群只使用本地判定时，保留 image_bytes / image_hashes 给图片黑名单；
            # 不解码、重编码，也不构造后续可能发往模型的 data URI。
            materials.pop("vision_images", None)
            materials.pop("image_disclosure", None)
            updated = context.evolve(materials=materials)
            return StageResult.cont(updated.note("image:skipped:llm_disabled"))
        kept = tuple(materials.get("image_bytes") or ())
        slots = int(materials.get("image_slots") or len(kept))
        if not kept:
            hashes = tuple(materials.get("image_hashes") or ())
            if slots or hashes:
                dropped = int(materials.get("image_over_limit") or 0)
                if not getattr(policy, "vision_image_max", 0):
                    dropped = slots
                materials["image_disclosure"] = render_disclosure(
                    slots=slots, attached=0, dropped=dropped,
                    unreadable=max(0, max(slots, len(hashes)) - dropped)
                )
                return StageResult.cont(context.evolve(materials=materials))
            return StageResult.cont(context)

        limit = max(0, int(getattr(policy, "vision_image_max", 0) or 0))
        dropped_over_limit = max(0, len(kept) - limit) + int(materials.get("image_over_limit") or 0)
        chosen = kept[:limit] if limit else []

        normalized: list[tuple[str, bytes, str]] = []
        unreadable = 0
        for url, data in chosen:
            if not data:
                # 拿到了空字节 → 这张**没送出去**，必须计入披露
                unreadable += 1
                continue
            payload = data
            fmt = str(getattr(policy, "vision_convert_format", "jpeg") or "jpeg")
            if getattr(policy, "vision_normalize_enable", True):
                #: ★ v0.68.2：归一化也是**真解码**（48MP 实测 ~0.58s）—— 同样丢线程池，
                #: 否则这一条带图消息仍会把事件循环按住半秒（与上面算指纹同一个理由）。
                converted = await asyncio.to_thread(
                    normalize_image_bytes,
                    data,
                    fmt=fmt,
                    max_side=int(getattr(policy, "vision_convert_max_side", 0) or 0),
                    quality=int(getattr(policy, "vision_convert_quality", 0) or 0),
                    supported_formats=tuple(
                        getattr(policy, "vision_supported_formats", ()) or ()
                    ),
                )
                if converted:
                    payload = converted
            normalized.append((url, payload, fmt))

        #: 超预算时这里会**重新编码每张图**（同样是 CPU 密集）⇒ 一起丢线程池。
        normalized, dropped_budget = await asyncio.to_thread(
            _apply_byte_budget, policy, normalized
        )

        uris = [to_data_uri(data, fmt=fmt) for _url, data, fmt in normalized]
        uris = [u for u in uris if u]

        materials["vision_images"] = tuple(uris)
        materials["image_disclosure"] = render_disclosure(
            slots=slots,
            attached=len(uris),
            dropped=dropped_over_limit + dropped_budget,
            unreadable=0,
        )

        updated = context.evolve(materials=materials)
        if uris:
            updated = updated.note(f"vision:prepared:{len(uris)}")
        if dropped_over_limit:
            updated = updated.note(f"vision:over_limit:{dropped_over_limit}")
        if dropped_budget:
            updated = updated.note(f"vision:over_budget:{dropped_budget}")
        return StageResult.cont(updated)


def _apply_byte_budget(
    policy: Any, images: list[tuple[str, bytes, str]]
) -> tuple[list[tuple[str, bytes, str]], int]:
    """先尝试压缩，再按顺序保留能放入预算的图片和统计遗漏数。"""
    budget_mb = int(getattr(policy, "vision_total_max_mb", 0) or 0)
    if budget_mb <= 0 or not images:
        return images, 0
    budget = budget_mb * MB
    total = sum(len(data) for _u, data, _f in images)
    if total <= budget:
        return images, 0

    reencoded: list[tuple[str, bytes, str]] = []
    for url, data, fmt in images:
        converted = normalize_image_bytes(
            data,
            fmt=fmt,
            max_side=int(getattr(policy, "vision_convert_max_side", 0) or 0),
            quality=int(getattr(policy, "vision_convert_quality", 0) or 0),
            supported_formats=(),
            force=True,  # 已经超预算了，这次不图省 CPU
        )
        # 转码可能让已压缩的小图变大，保留较小的那份。
        reencoded.append((url, converted if converted and len(converted) < len(data) else data, fmt))
    total = sum(len(data) for _u, data, _f in reencoded)
    if total <= budget:
        return reencoded, 0

    kept: list[tuple[str, bytes, str]] = []
    running = 0
    for item in reencoded:
        size = len(item[1])
        if running + size > budget:
            continue
        kept.append(item)
        running += size
    return kept, len(reencoded) - len(kept)


def render_disclosure(
    *, slots: int, attached: int, dropped: int, unreadable: int
) -> str:
    """向模型**如实披露**图片缺失（没有缺失时返回空串）。

    为什么必须有：少了图却不说明，模型会把"看到的部分"当成"全部"，
    于是"这条没问题"这个结论本身就是错的 —— 那比漏审更危险，
    因为它看起来是有依据的。
    """
    slots = max(0, int(slots))
    attached = max(0, int(attached))
    dropped = max(0, int(dropped))
    unreadable = max(0, int(unreadable))
    # 兜底：明明有图片位，却一张都没送出去，而调用方又没把它记成
    # dropped / unreadable —— 这种情况**更要披露**（否则模型以为这条消息没有图）。
    missing = max(0, slots - attached)
    if missing > dropped + unreadable:
        unreadable = missing - dropped
    if dropped <= 0 and unreadable <= 0:
        return ""
    pieces = [f"共附带 {attached} 张图片"]
    if dropped > 0:
        pieces.append(f"另有 {dropped} 张因超出上限或体积预算未随附")
    if unreadable > 0:
        pieces.append(f"另有 {unreadable} 张无法读取")
    return (
        f"（说明：本条消息图片位共 {slots} 处，" + "；".join(pieces) +
        "。以上并非全部内容。）"
    )


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*IMAGE_CONFIG_KEYS)

    # 规则与阶段都挂在核心注册表上 —— 本功能只贡献"取字节 + 算哈希"这件新事。
    ctx.add_rule(ImageBlacklistRule())

    fetcher = ctx.service("media")
    if fetcher is None:
        ctx.warn("素材获取服务不可用，图片哈希黑名单阶段已跳过")
        return
    # 插在采集之后（此时 attachments 已解析）、判定之前（规则要用哈希）。
    ctx.add_stage(ImageHashStage(fetcher), after="collect")
    # 归一化 / 体积预算 / 披露 —— 紧贴哈希之后：
    # 图片在这一步**只下载一次**，字节从 materials 里直接复用（见 ImageHashStage）。
    ctx.add_stage(VisionPrepareStage(fetcher), after="image_hash")


IMAGE_FEATURE = FeatureSpec(
    name="image",
    provide=provide,
    install=install,
    description="图片：哈希黑名单（不需视觉模型即可拉黑）+ 送审准备（归一化/体积预算/如实披露）",
)


__all__ = [
    "DEFAULT_MAX_IMAGES",
    "VisionPrepareStage",
    "render_disclosure",
    "IMAGE_CONFIG_KEYS",
    "IMAGE_FEATURE",
    "ImageHashStage",
    "install",
    "provide",
]
