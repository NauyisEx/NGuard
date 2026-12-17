"""图片哈希黑名单规则 —— 命中即违规，**不需要视觉模型**。

它在整条图片链里的位置：

* **不需要模型**：只要"取字节 → 算指纹 → 查表"三步，因此可以独立于图片语义审查上线；
* **优先级高**：命中黑名单的图是运营**手动确认过**的，不该再交给模型重新判定
  （浪费调用，还可能因为模型波动被放过）；
* **零信任**：指纹来自我们自己对字节的计算，不信任平台给的任何标识字段。

**两个指纹、两条轨**（见 ``infra/imagecache.py``）：

* ``sha256`` 前缀命中 —— 无歧义，字节完全一致；
* 感知指纹（pHash）相似命中 —— **"同一张图被平台重新编码 / 换账号上传"唯一的
  命中途径**，有误判面，因此可关、可调阈值。

图片指纹由 :class:`features.image_feature.ImageHashStage` 在采集阶段算好，
经 ``RuleContext.materials["image_hashes"]`` 与 ``materials["image_phash"]``
（**同序对齐**）传到这里。

**分表**（v0.68.0，用户要求"照着文字黑名单重做一遍"）
------------------------------------------------------
黑名单从"一条哈希属于一个范围"改成**多张表、每表自带后果**
（三表模型见 ``infra/storage_imagelists.py``）。本规则随之改成：
**把所有命中表收齐**，而不是"命中第一条就返回" ——

* 去重按**表**：一条消息里的多张图命中同一张表，那是"一张表命中"，
  不是"命中两次"（否则动作重复、表名重复）；
* 命中表经 ``RuleResult.hit_lists`` 交给决策层（形状与词表侧的 ``wl_hits``
  一致），由 ``core.decision.wordlist_summary`` 统一做
  "**动作并集 / force 强制 / 禁言取最大 / 只上报收窄**"——两边共用一套语义，
  免得"图片表的勾选"和"词表勾选"在真机上表现不一样；
* ``severity`` 取命中表里的最大值；表里没设（``0``）才用规则级默认值
  （``advanced.severity_image_black``）。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .. import keys
from ..models import MessageEnvelope, RuleContext, RuleResult
from .base import BaseRule, empty_pass

DEFAULT_SEVERITY = 9

#: 感知哈希阈值的**兜底默认值**，与内部设置 schema 里的默认值一致。
#: 为什么这里是字面量而不是 ``from infra import perceptual``：``core/`` 里
#: **没有任何模块依赖 ``infra``**，规则层去 import 适配层会开一个不该有的方向
#: （core 是引擎、infra 是适配器）。配置项本身的默认值定义在 schema 里，
#: 这里只是"读不到配置时"的最后兜底，有测试之外的契约靠注释对齐。
DEFAULT_PHASH_MAX_DISTANCE = 16

#: 每轮比对的行预算的**兜底默认值**，与内部设置 schema 的
#: ``advanced.image_list_match_rows`` 一致。放在这里的理由同上面那个常量：
#: ``core/`` 不依赖 ``infra``，内部 schema 才是默认值的出处，这里只是兜底。
#:
#: ★ 为什么这个数必须存在（v0.68.0）：旧实现把 ``LIMIT 2000`` 写死在 SQL 里，
#: 超出的老条目**在库里但拦不住**、而且没有任何提示。现在它是保护值，
#: 撞上限时存储层会打日志告警。
DEFAULT_MATCH_ROWS = 20000


class ImageBlacklistRule(BaseRule):
    """命中图片哈希黑名单即判违规。"""

    name = "image_blacklist"
    enabled_path = keys.IMAGE_BLACKLIST_ENABLE
    default_enabled = True
    default_severity = DEFAULT_SEVERITY

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        materials = getattr(ctx, "materials", None)
        if not isinstance(materials, Mapping):
            return empty_pass(self.name)

        hashes = materials.get("image_hashes")
        if not isinstance(hashes, (list, tuple)) or not hashes:
            return empty_pass(self.name)

        extra = getattr(ctx, "extra", None)
        blacklist = extra.get("image_blacklist") if isinstance(extra, Mapping) else None
        if blacklist is None:
            # 未装配黑名单服务：既不能判合规也不能判违规，如实返回未判定。
            # 返回 PASS 会让"黑名单没生效"变成静默失效。
            return RuleResult.undecided(self.name, reason="图片黑名单服务未装配")

        #: 表里 ``severity=0`` 视为"**没设**"，用规则级默认值兜底。
        #: 为什么不能直接取 0：``decide`` 会拿它跟处置阈值比，0 ⇒ 连阈值都过不了
        #: ⇒ **命中之后什么都不发生**，这就是本项目最忌讳的静默放行。
        rule_severity = self.severity_of(
            ctx, keys.ADV_SEVERITY_IMAGE_BLACK, DEFAULT_SEVERITY
        )

        #: ★ v0.68.0：**必须**走分表匹配。取不到就**如实说"版本不一致"**，
        #: 不能在这里 `getattr(..., None)` 后静默跳过 —— 那等于黑名单整体失效
        #: 却看起来一切正常（本项目的"静默少做"红线）。
        matcher = getattr(blacklist, "match_lists", None)
        if not callable(matcher):
            return RuleResult.undecided(
                self.name, reason="图片黑名单服务不支持分表匹配（版本不一致）"
            )

        # 感知指纹与 ``image_hashes`` **同序**；空串 = 这张只有精确哈希可用
        # （开关关闭、或该图指纹不稳被主动放弃）。阈值 ≤0 等价于只走精确轨。
        phashes = materials.get("image_phash")
        phashes = phashes if isinstance(phashes, (list, tuple)) else ()
        max_distance = self._max_distance(ctx)
        row_budget = self._row_budget(ctx)

        #: 按**表**去重：一条消息里的多张图可能命中**同一张表**，
        #: 那是"一张表命中"，不是"命中两次"（否则动作重复、表名重复）。
        #: 同一张表被多张图命中时，保留**距离最小**的那条（更像/更确定）。
        hits: dict[int, Mapping[str, Any]] = {}
        for index, image_hash in enumerate(hashes):
            if not isinstance(image_hash, str) or not image_hash:
                continue
            probe = str(phashes[index]) if index < len(phashes) else ""
            try:
                found = await matcher(
                    image_hash,
                    group_ref=envelope.group_ref,
                    phash=probe,
                    max_distance=max_distance,
                    default_severity=rule_severity,
                    row_budget=row_budget,
                )
            except Exception:
                # 单张查询失败不影响其它图，也不影响其它规则
                continue
            for item in found or ():
                if not isinstance(item, Mapping):
                    continue
                key = _list_key(item)
                previous = hits.get(key)
                if previous is None or _distance_of(item) < _distance_of(previous):
                    hits[key] = item
        if not hits:
            return empty_pass(self.name)

        #: 顺序稳定：严重度降序、同严重度按表 id 升序（与词表侧的并列规则一致），
        #: 这样把同一条消息跑两遍，得到的 `names` / `category` 逐字相同。
        ordered = sorted(hits.items(), key=lambda kv: (-_severity_of(kv[1]), kv[0]))
        items = tuple(item for _key, item in ordered)
        names = [str(item.get("name") or "") for item in items if item.get("name")]
        table_severity = max(_severity_of(item) for item in items)
        return RuleResult.violation(
            self.name,
            #: 表里设了就听表的（**不篡改**成规则级默认值），没设才用默认。
            severity=table_severity if table_severity > 0 else rule_severity,
            category=_category(names),
            reason=_reason(items),
            hit_lists=items,
        )

    @staticmethod
    def _row_budget(ctx: RuleContext) -> int:
        """读"每轮比对最多取多少条"（``advanced.image_list_match_rows``）。

        读不到 ``settings`` 时返回 ``0`` ⇒ 服务层**不传**这个参数，由存储层用
        自己的默认值。**刻意不在这里回落到一个数字**：传 ``0`` 过去会被存储层
        的 ``max(1, ...)`` 夹成 1（等于只比对一条），那会让黑名单几乎全体失效
        —— 比"用默认值"危险得多。

        读到配置却读成一个非法值（负数 / 字符串）时同样返回 0。
        """
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return 0
        try:
            return max(
                0,
                int(
                    settings.get_int(
                        keys.ADV_IMAGE_LIST_MATCH_ROWS,
                        DEFAULT_MATCH_ROWS,
                        minimum=0,
                    )
                ),
            )
        except Exception:
            return 0

    @staticmethod
    def _max_distance(ctx: RuleContext) -> int:
        """**旧表回退路径**用的阈值（分表路径已经不用它了，见下）。

        v0.68.0 起，每张黑名单表的阈值与开关都在**表自己身上**
        （``image_list_defs.phash_max_distance`` / ``phash_enable``），
        由存储层 ``_match()`` 逐表读取 —— 只有"迁移没成功、仍在读旧单表"
        的那条回退路径才需要这里算一个统一值。

        读法：优先 ``ctx.policy``（本群策略快照），读不到再退 ``settings``；
        任何失败一律返回 ``0``（=只用精确轨，**保守**）—— 感知轨是有误判面的
        那一轨，配置层出问题时应该关掉它，而不是按默认值放开。
        """
        policy = getattr(ctx, "policy", None)
        if policy is not None:
            try:
                if not bool(getattr(policy, "image_phash_enable", True)):
                    return 0
                return max(0, int(getattr(policy, "image_phash_max_distance", 0) or 0))
            except Exception:
                return 0
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return 0
        # 这条路径只服务于"没有本群策略快照"的调用场景（单测、直连调用）：
        # 此时读到的必然是全局值，能用但不是本群的口径 —— 所以它排在 policy 后面，
        # 而不是并列。
        try:
            if not settings.get_bool(keys.IMAGE_PHASH_ENABLE, True):
                return 0
            return max(
                0,
                int(
                    settings.get_int(
                        keys.ADV_IMAGE_PHASH_MAX_DISTANCE,
                        DEFAULT_PHASH_MAX_DISTANCE,
                        minimum=0,
                        maximum=128,
                    )
                ),
            )
        except Exception:
            return 0


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _list_key(item: Mapping[str, Any]) -> int:
    """命中项的**表标识**（用于同一张表去重）。

    新路径的存储层给 ``id``；回退项与前端历史字段用 ``list_id`` —— 两个都认。
    都没有时返回 ``0``（回退项就是这一档，语义上只有"旧表"一张）。
    """
    for key in ("id", "list_id"):
        if item.get(key) is not None:
            return _as_int(item.get(key))
    return 0


def _severity_of(item: Mapping[str, Any]) -> int:
    return _as_int(item.get("severity"))


def _distance_of(item: Mapping[str, Any]) -> int:
    """距离越小越确定。精确命中是 0，因此天然排在感知命中之前。"""
    return _as_int(item.get("distance"))


def _category(names: Sequence[str]) -> str:
    """``category`` 里**必须带出表名** —— 否则事后只看到一条"图片黑名单"，
    查不出"因为哪张表"（与词表侧的 ``命中词表「X」`` 同口径）。

    最多列 3 张，多出来的折成数量：``category`` 会进记录与通知，不能无限长。
    """
    if not names:
        return "图片黑名单"
    shown = "、".join(names[:3])
    extra = len(names) - 3
    if extra > 0:
        shown += f" 等 {len(names)} 张"
    return f"图片黑名单「{shown}」"


def _describe(item: Mapping[str, Any]) -> str:
    """单张表的命中描述：**区分两条轨**，并带上表名。

    为什么要区分：排查"明明拉黑了怎么还命中不了"时，
    「精确命中」说明字节一致、「相似命中」说明是跨转码认出来的 ——
    两者的含义与后续该查什么都完全不同，糊成一句会让排障无从下手。
    ⚠️ 这里**只出现哈希前缀**，绝不带上任何图片内容或拉黑原因措辞。
    """
    prefix = str(item.get("hash") or "")[:16]
    name = str(item.get("name") or "").strip()
    label = f"表「{name}」" if name else "旧表"
    if str(item.get("via") or "") == "phash":
        return f"{label}感知指纹相似（差 {item.get('distance', '?')} 位；库内 {prefix}）"
    return f"{label}精确哈希前缀 {prefix}"


def _reason(items: Sequence[Mapping[str, Any]]) -> str:
    """把命中结果写成人话（**每张命中表一句**，最多 3 句）。"""
    parts = [_describe(item) for item in list(items)[:3]]
    extra = len(items) - len(parts)
    text = "；".join(parts)
    if extra > 0:
        text += f"；另有 {extra} 张表命中"
    return f"命中已拉黑的图片：{text}"


__all__ = ["ImageBlacklistRule"]
