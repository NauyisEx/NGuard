"""复读去重功能 —— 激活早已就位的 ``CacheGate``。

这个功能是本项目扩展性的**第一次实战验证**：它需要

* 一个新服务（``dedup``）—— 由 ``provide`` 自带，**主干不用改**；
* 一个新阶段（``dedup_write``）—— 由 ``install`` 追加，**核心阶段不用改**；
* 一组新配置键 —— 由 ``declare_keys`` 声明，契约测试自动核对。

`CacheGate` 早在第一阶段就已经在分发链里就位（当时读不到 dedup 服务就"不表态"），
所以这次连分发链都不用碰。

**判定写入与查询是分开的**，这一点很关键：

* 查询发生在**分发阶段**（缓存命中就根本不进审核链，省下模型调用）；
* 写入发生在**审核链末尾**（此时才知道判定结果）。

而且写入必须满足严格前提 —— 只有「全部规则都明确判定通过」才缓存。
未判定（超时 / 模型失败 / 输出非法）**一律不缓存**，
否则一次偶发失败会被永久固化成"这条内容永远合规"。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.collect import is_image_only
from core.context import MATERIAL_AUDIT_INCOMPLETE, MATERIAL_LOCAL_CHECK_INCOMPLETE
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import Verdict
from core.stages import StageResult
from infra.dedup import (
    DEFAULT_MAX_HITS,
    DEFAULT_FINGERPRINT_LEN,
    DEFAULT_IMAGE_MAX_HITS,
    DEFAULT_IMAGE_MAX_PER_GROUP,
    DEFAULT_IMAGE_TTL_MINUTES,
    DEFAULT_MAX_PER_GROUP,
    DEFAULT_TTL_MINUTES,
    RepeatDedup,
)

_log = get_logger()

CACHE_CONFIG_KEYS: tuple[str, ...] = (
    keys.DEDUP_ENABLE,
    keys.DEDUP_CACHE_SIZE,
    keys.DEDUP_TTL_MINUTES,
    keys.DEDUP_MAX_HITS,
    keys.ADV_DEDUP_FINGERPRINT_LEN,
    # 图片缓存**独立**的一套（2026-10-04 用户要求"图片单独做长 TTL"）
    keys.DEDUP_IMAGE_TTL_MINUTES,
    keys.DEDUP_IMAGE_CACHE_SIZE,
    keys.DEDUP_IMAGE_MAX_HITS,
)


def provide(ctx: FeatureContext) -> None:
    ctx.provide("dedup", _build_dedup)


def _build_dedup(services: Mapping[str, Any]) -> RepeatDedup:
    settings = services.get("settings")
    dedup = RepeatDedup(enabled=False, clock=services.get("clock"), store=services.get("store"))
    if settings is not None:
        configure_cache(dedup, settings)
    return dedup


def configure_cache(dedup: RepeatDedup, settings: Any) -> None:
    dedup.configure(
        enabled=settings.get_bool(keys.DEDUP_ENABLE, True),
        max_per_group=settings.get_int(
            keys.DEDUP_CACHE_SIZE, DEFAULT_MAX_PER_GROUP, minimum=1),
        ttl_minutes=settings.get_int(
            keys.DEDUP_TTL_MINUTES, DEFAULT_TTL_MINUTES, minimum=0),
        max_hits=settings.get_int(
            keys.DEDUP_MAX_HITS, DEFAULT_MAX_HITS, minimum=0),
        fingerprint_len=settings.get_int(
            keys.ADV_DEDUP_FINGERPRINT_LEN,
            DEFAULT_FINGERPRINT_LEN,
            minimum=8,
            maximum=64,
        ),
        # 图片缓存独立参数：TTL 默认 7 天（表情包长期重复出现），
        # 容量与命中上限单设（命中上限**必须保留**，见 DEFAULT_IMAGE_MAX_HITS 的说明）。
        image_ttl_minutes=settings.get_int(
            keys.DEDUP_IMAGE_TTL_MINUTES,
            DEFAULT_IMAGE_TTL_MINUTES,
            minimum=0,
        ),
        image_max_per_group=settings.get_int(
            keys.DEDUP_IMAGE_CACHE_SIZE,
            DEFAULT_IMAGE_MAX_PER_GROUP,
            minimum=1,
        ),
        image_max_hits=settings.get_int(
            keys.DEDUP_IMAGE_MAX_HITS,
            DEFAULT_IMAGE_MAX_HITS,
            minimum=0,
        ),
    )


async def _load_cache_settings(services: Mapping[str, Any]) -> None:
    dedup = services.get("dedup")
    settings = services.get("settings")
    if isinstance(dedup, RepeatDedup) and settings is not None:
        configure_cache(dedup, settings)


class ImageRepeatStage:
    """**纯表情包刷屏只审一次** —— 这是实打实的一笔钱。

    为什么需要它（真机成本）
    ------------------------
    复读去重的指纹来自**送审文本**，而一张纯表情包没有文本 ——
    于是"同一张图被刷 20 次"每次都重新下载、重新算哈希、重新送模型。
    用户点名的成本重点就是这里。

    ⚠️ 三个必须写清楚的设计点：

    1. **锚点是 ``image_hash``**：图片指纹要先有图片哈希，而算哈希要下载图片。
       所以这条优化**省的是模型调用，不是下载** —— 但模型调用贵得多。
       锚点不存在时装配期直接报错（``AssemblyConflict``），不会静默失效。
    2. **只在"这条消息没有文本"时短路**。同图 + 不同文字必须各自送审：
       否则把违规文字配在一张常用表情包上，就能永久豁免 —— 那是绕过通道。
    3. **命中要计数**：短路会变成 ``short_circuit:image_dedup`` 的 skip 原因，
       "因为复读省了多少次判定"必须看得见（见 ``CorePipeline`` 的处理）。
    """

    name = "image_dedup"
    enabled_path = None

    def __init__(self, dedup: Any) -> None:
        self._dedup = dedup

    async def run(self, context: Any) -> StageResult:
        dedup = self._dedup
        #: ★ 模拟模式与自检同一条纪律：**试算不碰缓存**。
        #: ``RepeatDedup.check`` 会在命中时**递增命中计数并落盘**（见
        #: infra/dedup.py:373-390），``DedupWriteStage`` 更会直接 store/drop ——
        #: 都不是"只读"。模拟必须短路，否则"不写库"就是假话。
        if dedup is None or context.selftest or getattr(context, "simulate", False):
            return StageResult.cont(context)

        hashes = tuple(context.materials.get("image_hashes") or ())
        if (
            context.materials.get("wl_hits")
            or context.materials.get(MATERIAL_AUDIT_INCOMPLETE)
            or context.materials.get(MATERIAL_LOCAL_CHECK_INCOMPLETE)
        ):
            return StageResult.cont(context)  # 本地命中或材料不完整时不能沿用通过缓存。
        if len(hashes) < int(context.materials.get("image_slots") or 0):
            return StageResult.cont(context.note("image_dedup:incomplete"))
        if not hashes:
            return StageResult.cont(context)

        # 图文、卡片、引用等内容不能只凭相同图片就跳过审核。
        if not is_image_only(context.envelope):
            return StageResult.cont(context)

        verdict = dedup.check_images(context.envelope, hashes, has_text=False)
        if not getattr(verdict, "suppress", False):
            # 没命中就正常往下走。注意"达到命中上限 → 强制复检"也是不 suppress，
            # 但那是**设计上的复检**，记一条诊断说明它不是漏审。
            if getattr(verdict, "fingerprint", ""):
                return StageResult.cont(context.note("image_dedup:review_again"))
            return StageResult.cont(context)

        # 这组图**之前已判定通过** → 不必再花钱
        #
        # ⚠️ 这里一共产出**三个不同的串**，别混（2026-10-17 明确写下来）：
        #   1. `image_dedup:hit:<n>` —— **诊断串**（给人看"省了几次判定"），下行的 note；
        #   2. `short_circuit:image_dedup` —— `StagePipeline` 用阶段名生成的 **skip_reason**
        #      （见 core/stages.py 的 `evolve(short_circuit=name)` 与 core/pipeline.py 的短路分支）；
        #   3. `image_dedup_hit` —— 真正交给 `core/raw_sink.should_archive` 的
        #      **补落盘原因码**（登记在 `SHORT_CIRCUIT_ARCHIVE` + `_ARCHIVE_EXACT`）。
        #
        # ★ 为什么第 3 个必须存在：短路的是**送审**，不是**记录** —— 不补落盘的话，
        #   用户引用这张图发「群守卫撤回」只会得到"查不到记录"，而面板「原始记录」里
        #   也根本没有那一行。补落盘由 **core/pipeline.py 的短路分支**统一做
        #   （本阶段只负责短路，落盘口径全在 core/raw_sink.py 一处）。
        return StageResult.stop(context.note(f"image_dedup:hit:{getattr(verdict, 'hits', 1)}"))


class DedupWriteStage:
    """审核链末尾的缓存写入阶段。

    三条判断，缺一不可：

    1. **自检模式不写** —— 自检是"试算"，不该污染缓存；
    2. **判定违规 / 可疑 → ``drop``** —— 移除已有缓存项，防止误判固化；
    3. **只有全部规则明确 PASS 才 ``store``** —— 有 UNDECIDED 就不缓存。

    图片复读的缓存同样在这里写/删（口径与 :class:`ImageRepeatStage` 一致）。
    """

    name = "dedup_write"
    enabled_path = None

    def __init__(self, dedup: Any) -> None:
        self._dedup = dedup

    async def run(self, context: Any) -> StageResult:
        dedup = self._dedup
        #: ★ 模拟模式与自检同一条纪律：**试算不碰缓存**。
        #: ``RepeatDedup.check`` 会在命中时**递增命中计数并落盘**（见
        #: infra/dedup.py:373-390），``DedupWriteStage`` 更会直接 store/drop ——
        #: 都不是"只读"。模拟必须短路，否则"不写库"就是假话。
        if dedup is None or context.selftest or getattr(context, "simulate", False):
            return StageResult.cont(context)

        decision = context.decision
        if decision is None:
            return StageResult.cont(context)

        hashes = tuple(context.materials.get("image_hashes") or ())
        # ⚠️ 同 :meth:`ImageRepeatStage`：判断"有没有文本"要用**用户正文**，
        #    否则图片缓存永远写不进去（口径必须与读取端一致，否则缓存永不命中）。

        if decision.violated or decision.rule_names or decision.suspect:
            dedup.drop(context.envelope)
            if hashes:
                # 违规的图**必须**从图片缓存里删掉 —— 否则第一次误判会被固化
                dedup.drop_images(context.envelope, hashes)
            return StageResult.cont(context.note("dedup:dropped"))

        results = context.rule_results
        if not results:
            # 一条规则都没跑（例如全部通道关闭）→ 没有"通过"可言，不缓存
            return StageResult.cont(context)

        if any(r.verdict is not Verdict.PASS for r in results):
            # 存在未判定（超时/失败/输出非法）→ 不缓存，避免把偶发失败永久固化
            return StageResult.cont(context.note("dedup:not_cached:undecided"))

        if context.materials.get(MATERIAL_AUDIT_INCOMPLETE):
            return StageResult.cont(context.note("dedup:not_cached:incomplete_text"))
        if context.materials.get(MATERIAL_LOCAL_CHECK_INCOMPLETE):
            return StageResult.cont(context.note("dedup:not_cached:local_check_incomplete"))
        if (context.materials.get("image_disclosure")
                or len(hashes) < int(context.materials.get("image_slots") or 0)
                or (hashes and context.policy.rule_enabled("llm")
                    and len(context.materials.get("vision_images") or ()) < len(hashes))):
            return StageResult.cont(context.note("dedup:not_cached:incomplete_images"))
        dedup.store(context.envelope)
        note = "dedup:stored"
        if hashes and is_image_only(context.envelope) and dedup.store_images(
            context.envelope, hashes, has_text=False
        ):
            note = "dedup:stored:images"
        return StageResult.cont(context.note(note))


class ClearCacheCommand:
    """`群守卫清除缓存` —— 把复读去重缓存清掉，让消息重新送审。**仅管理员。**

    为什么必须有它（用户 2026-10-04 提的三个问题里有两个是它）
    -----------------------------------------------------------
    复读去重缓存的是"**这条内容判定通过**"。可一旦**判定依据变了**
    （改了提示词、调了阈值、加了词表、拉黑了某张图），那份缓存就**过期成了错的**：

    * 更新提示词后，同样的内容仍被当成"已判过、不违规"直接略过 ——
      新提示词永远不生效；
    * 拉黑某张图后，那张图（连同它的缓存）仍被略过 ——
      **黑名单规则根本没机会跑**，表现为"拉黑不起作用"。

    真机日志（03:50 那一次）把第二点钉得很死：
    ```
    03:50:12  群守卫拉黑 [图片]                              ← 拉黑成功
    03:50:30  原因=dedup_hit:6068936b…                      ← 被缓存拦下
    03:50:42  原因=dedup_hit:6068936b…                      ← 又被拦下
    ```

    ⚠️ 本命令清的是**全部**「判定通过」的缓存，不只是本群 —— 所以它同时给了
    "全局重置"这个能力（改了插件级设置后想整体重来）。只清本群的场景由
    **拉黑命令自动触发**（见 ``image_command_feature``）。
    """

    name = "群守卫清除缓存"
    aliases = ()
    admin_only = True
    pattern = None
    help = "用法：群守卫清除缓存 —— 清掉复读去重缓存，让之前被略过的消息重新送审"
    detail = (
        "把复读去重缓存**全部清空**。用途：你改了提示词 / 阈值 / 词表之后，"
        "之前被判定为「不违规」并缓存下来的内容会被重新送审，而不是继续被略过。\n"
        "⚠️ 它清的是**所有群**的缓存（等价于「判定依据整体重置」）。\n"
        "拉黑某张图时**不需要**手动执行 —— 拉黑成功会自动清掉本群缓存。\n"
        "清掉只是让它们**重新判一次**，不会改变任何配置。\n"
    )
    examples = ("群守卫清除缓存",)

    async def run(self, ctx: Any) -> str:
        dedup = ctx.services.get("dedup")
        if dedup is None:
            return "缓存服务不可用（可能未装配或已按配置关闭）。"
        try:
            removed = int(dedup.clear())
        except Exception as exc:
            _log.warning("[N-Guard] 清除复读缓存失败：%s", type(exc).__name__)
            return "清除缓存失败，请检查插件日志。"
        return f"已清除 {removed} 条复读缓存；这些内容下次出现时会重新送审。"


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*CACHE_CONFIG_KEYS)
    ctx.on_startup("dedup_settings", _load_cache_settings)
    dedup = ctx.service("dedup")
    if dedup is None:
        ctx.warn("去重服务不可用，复读去重功能已跳过")
        return
    # 图片复读插在 `vision_prepare` **之前**：
    # 位置唯一确定（不依赖"同锚点靠注册顺序"那条规则），
    # 而且必须早于归一化 —— 命中的话连归一化那点 CPU 都省掉。
    ctx.add_stage(ImageRepeatStage(dedup), before="vision_prepare")
    ctx.add_stage(DedupWriteStage(dedup))
    # 清缓存入口：判定依据（提示词 / 阈值 / 词表 / 黑名单）变了之后，
    # 旧缓存会过期成错的 —— 必须有一个显式的手动出口。
    #: ⚠️ 2026-10-11 起**不再注册群内「群守卫清除缓存」**（用户要求精简）。
    #: 「数据清理」页里本来就有清除缓存（分类如实、范围可选），能力没减少。


CACHE_FEATURE = FeatureSpec(
    name="cache",
    provide=provide,
    install=install,
    description="复读去重：相同文字 / 相同表情包都只审一次，命中上限强制复检",
)


__all__ = [
    "CACHE_CONFIG_KEYS",
    "drop_dedup_cache",
    "CACHE_FEATURE",
    "DEFAULT_MAX_HITS",
    "DedupWriteStage",
    "ImageRepeatStage",
    "install",
    "provide",
]


def drop_dedup_cache(services: Any, group_ref: str = "") -> int:
    """清掉复读缓存，返回清掉的条数。**绝不抛异常。** ``group_ref=""`` 表示全部。

    为什么做成独立函数而不是只在命令里清（用户 2026-10-04 报的第 2 条）
    -------------------------------------------------------------------
    复读缓存缓存的是"**这条内容判定通过**"。一旦**判定依据变了**，那份缓存就
    过期成了错的 —— 同样的内容会被当成"已判过、不违规"直接略过，
    **新依据永远不生效**。而"判定依据"会在**多个地方**被改：

    * 面板「设置」保存（阈值、词表、插件级提示词）；
    * 面板「群与绑定 → 某群的配置」保存（**群提示词就在这里**）；
    * 群内命令 `群守卫设置`；
    * 拉黑 / 解除拉黑某张图。

    所以清缓存**不能只挂在某一个入口**：哪个入口改了依据，哪个入口就得清。
    做成一个函数，是为了让每个入口都调**同一份**逻辑，而不是各写一遍。

    ⚠️ 失败返回 0 并**留痕**，绝不抛异常 —— 面板保存已经成功了，
    不能因为清缓存失败把整次保存回滚掉（那才是更坏的结果）。
    """
    dedup = services.get("dedup") if isinstance(services, Mapping) else None
    if dedup is None:
        return 0
    try:
        removed = int(dedup.clear(str(group_ref or "")))
    except Exception as exc:
        _log.warning("[N-Guard] 清除复读缓存失败：%s", type(exc).__name__)
        return 0
    # 清掉了才记：没清任何东西时打日志只会刷屏。
    if removed:
        _log.info(
            "[N-Guard] 判定依据已变更，清掉 %d 条复读缓存（这些内容会重新送审）",
            removed,
        )
    return removed
