"""复读去重 —— 大群里"同一句话刷 N 遍"只审一次。

为什么值得单独做一个功能
------------------------
在娱乐群里，复读（同一句话被多人或多轮重复）占消息量的很大比例。
每一条都送进语义模型是纯粹的浪费 —— 这是**省钱**功能，不是锦上添花。

三条安全约束（任何一条做错都会变成绕过审核的通道）
--------------------------------------------------

1. **只缓存「全部规则均判定通过」的内容**。未判定（超时 / 模型失败 / 输出非法）
   一律不缓存 —— 否则一次偶发失败会被永久固化成"这条内容永远合规"。
2. **命中次数有上限**，达上限后强制重新送审并重置计数。
   没有上限的话，攻击者只要把违规内容重复发够次数就能永久豁免。
3. **判定违规或可疑时必须 ``drop``**。否则第一次误判会被缓存固化。

数据结构：按群隔离的 LRU（``OrderedDict``）+ TTL，与图片哈希缓存同构。
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Any, Mapping

from core.log import get_logger
from core.models import AttachmentKind, DedupVerdict, MessageEnvelope
from core.validator import normalize_for_match
from infra.dedup_store import DedupMirror
from infra.storage_dedup import KIND_IMAGE, KIND_TEXT

_log = get_logger()


def _has_image(envelope: MessageEnvelope) -> bool:
    """这条消息带图片附件吗。取不到一律当"没有"（不因读字段失败改变去重行为）。"""
    try:
        for item in getattr(envelope, "attachments", ()) or ():
            if getattr(item, "kind", None) == AttachmentKind.IMAGE:
                return True
    except Exception:
        return False
    return False


def _user_text(envelope: MessageEnvelope) -> str:
    """**用户自己写的正文**（不含 ``[图片] xxx.jpg`` 这类附件标签）。

    为什么要单独区分它（2026-10-04 真机事故）
    ----------------------------------------
    "送审文本"（``compose_audit_text``）里含**附件标签与文件名**，
    拿它当复读指纹会出事：**同一张图重复发送时文件名相同** →

    * 第二条起被 ``CacheGate`` 以 ``dedup_hit`` 拦下，**图片完全不进审核**
      （图片黑名单因此永远跑不到，表现为"拉黑不生效"）；
    * 而真正该做这件事的**图片复读缓存**（按图片内容哈希）因为"文本非空"
      从不短路 —— 它的统计长期是 ``entries: 0``，等于白写。

    所以：**纯图片消息（没有用户正文）不参与文本复读去重**，
    交给按内容哈希的图片复读去做（那才是正确的指纹）。
    """
    try:
        return str(getattr(envelope, "text", "") or "").strip()
    except Exception:
        return ""

DEFAULT_MAX_PER_GROUP = 500
DEFAULT_TTL_MINUTES = 60
DEFAULT_FINGERPRINT_LEN = 32

#: 图片缓存**独立**的默认参数（2026-10-04 用户要求"图片单独做长 TTL"）。
#:
#: 为什么图片要和文本分开（而不是共用一组参数）：
#: * **表情包是静态资产**，同一张图会在数周到数月里反复出现；
#:   文本的 60 分钟 TTL 对图片明显偏短，等于白花钱重复送视觉模型；
#: * 反过来，**文本的缓存不该跟着变长** —— 聊天语境变化快，长 TTL 会让
#:   "上周判过的一句话"继续被当成"已判过"。
#:
#: ⚠️ 刻意**不设"永不过期"**（虽然 ``ttl_minutes=0`` 技术上支持）：
#: 1. 缓存是**纯内存**的，整进程重启即清空 —— "永久"名不副实；
#: 2. 更要紧的是**误判固化**：缓存只存"全部规则判定通过"，
#:    一旦某张擦边图被偶发误判为通过，长 TTL 会让它长期不再送审。
#:    30 天是"覆盖长时间重复出现"与"误判能自愈"之间的折中。
#: 3. ``image_max_hits`` **必须保留**（见模块开头的安全约束②）：
#:    它是防止"重复发够次数就永久豁免"的那道阀。
DEFAULT_IMAGE_TTL_MINUTES = 43200       # 30 天
DEFAULT_IMAGE_MAX_PER_GROUP = 2000      # 比文本大：图片条目多、且每条更值钱
DEFAULT_IMAGE_MAX_HITS = 20             # 与文本一致：安全阀，别设 0


def _subject_of(envelope: MessageEnvelope) -> str:
    """复读指纹的输入：**不截断的完整送审材料**。

    安全不变量：**去重视图必须 ⊇ 判定视图**（去重看到的内容不能比判定少）。
    少了才有绕过面 —— 攻击者可以构造"去重看不见、判定看得见"的消息。
    **多则无害**：去重看见的比判定多，只会让指纹更细（不同的消息不会被误判成
    同一条），不会让任何内容逃过判定（判定视图另有自己的上限约束）。
    所以这里用 ``max_len=0`` 取**完整**材料，而非判定用的 ``collect_max_audit_chars``。

    为什么不能复用判定上限（2026-10-07）：引用被**整体丢弃**时，两条"正文相同、
    引用不同"的消息送审文本会**一模一样**（都只剩正文）⇒ 指纹撞车 ⇒ 第二条被判
    复读跳过。那正是两条**内容不同**的消息被当成同一条 —— 去重语义不自洽。
    取不截断材料后，引用不同的两条指纹不再相同；完全相同（含引用）仍相同。

    ⚠️ 另注：这也顺带消除了"去重默认上限(8000)与判定配置上限不一致"的隐患 ——
    现在去重视图**与任何上限无关**，永远拿完整材料。
    """
    try:
        from core.collect import compose_audit_text

        # ``max_len=0`` = 不限长（见 core.compose.compose_audit_text_ex）。
        composed = compose_audit_text(envelope, max_len=0)
        if composed:
            return composed
    except Exception as exc:
        # 合成失败时退回正文 —— 但必须留痕：静默退回会让指纹口径
        # **悄悄变回"只看正文"**，而那正是我们要堵的绕过通道。
        # ⚠️ 退回后的视图可能**小于**判定视图（判定还含卡片/引用/附件），
        # 属于**必须留痕的降级**，不能当正常路径。
        _log.debug("[N-Guard] 送审文本合成失败，指纹退回正文：%s", type(exc).__name__)
    return envelope.text


class RepeatDedup:
    """复读去重缓存。实现 :class:`core.ports.DedupPort`。

    ⚠️ **缓存落盘**（2026-10-09）。图片 TTL 默认 30 天（见
    ``DEFAULT_IMAGE_TTL_MINUTES``，注释写着"表情包长期重复出现"），
    可缓存原先只在内存里 —— **一重启就归零**，于是早就判过、不必再审的
    表情包与复读被重新送进模型，直接变成费用。用户原话：
    「这样我一重启机器人缓存就没了，这显然会提高我的成本」。

    现在的形态是 **内存为主 + 写穿落盘**：

    * 查询仍然只读内存（分发链是同步接口，不能在那里 await 数据库）；
    * 每次**变更**（写入 / 淘汰 / 撤回 / 命中计数）同步镜像到
      ``dedup_cache``（见 ``infra/storage_dedup.py``）；
    * **第一次用到时**把上次运行留下的缓存读回内存（懒加载 ——
      本服务在装配期就被构造，那时 ``store`` 往往还没 ``initialize()``）。

    落盘的只有**不可逆指纹**（群键 / 消息键都是 sha256 派生值），
    没有消息文本、没有图片字节、没有附件地址。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_per_group: int = DEFAULT_MAX_PER_GROUP,
        ttl_minutes: int = DEFAULT_TTL_MINUTES,
        max_hits: int = 0,
        fingerprint_len: int = DEFAULT_FINGERPRINT_LEN,
        clock: Any = None,
        image_max_per_group: int = DEFAULT_IMAGE_MAX_PER_GROUP,
        image_ttl_minutes: int = DEFAULT_IMAGE_TTL_MINUTES,
        image_max_hits: int = DEFAULT_IMAGE_MAX_HITS,
        store: Any = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.max_per_group = max(1, int(max_per_group))
        self.ttl_seconds = max(0, int(ttl_minutes)) * 60
        #: 0 表示不设上限（不推荐，但允许运营自己决定）
        self.max_hits = max(0, int(max_hits))
        self.fingerprint_len = max(8, min(int(fingerprint_len), 64))
        self._clock = clock

        #: **图片**独立参数（见模块顶部 DEFAULT_IMAGE_* 的取舍说明）。
        #: 注意 TTL=0 仍然是"不过期"，但**容量上限永远生效** ——
        #: 所以"不过期"≠"无限增长"，仍受 LRU 约束。
        self.image_max_per_group = max(1, int(image_max_per_group))
        self.image_ttl_seconds = max(0, int(image_ttl_minutes)) * 60
        self.image_max_hits = max(0, int(image_max_hits))

        #: 群键 → OrderedDict[消息键, [存入时间, 命中次数]]
        #:
        #: ⚠️ **文本与图片分成两张表**（2026-10-04 改造）。
        #: 改之前两者共用一个桶：图片条目会把文本条目从"每群 N 条"的 LRU 里挤出去、
        #: 反之亦然 —— 那样"给图片一套独立 TTL/容量"根本无法实现。
        self._groups: dict[str, OrderedDict[str, list[Any]]] = {}
        self._image_groups: dict[str, OrderedDict[str, list[Any]]] = {}
        self._hits_total = 0
        self._suppressed_total = 0
        # Persistent capacity cleanup is a recovery/maintenance operation.
        # Running its window-function DELETE on every message made the
        # synchronous moderation path scan the full cache repeatedly.
        self._disk_caps_enforced = False

        #: 落盘镜像（可为 None store —— 嵌入式调用 / 单测不需要库）。
        #: 镜像本身不抛异常；失败只记账，去重照常按内存工作。
        self._mirror = DedupMirror(store)

    # -- 持久化 -------------------------------------------------------------

    def _ensure_loaded(self) -> None:
        """Load persisted state once and enforce disk caps once per process."""
        self._mirror.load(
            self._groups,
            self._image_groups,
            ttl_text=self.ttl_seconds,
            ttl_image=self.image_ttl_seconds,
            now=self._now(),
        )
        if self._disk_caps_enforced:
            return
        if not self._mirror.wired:
            # Pure in-memory use has no disk table to maintain. Per-bucket
            # capacity is still enforced synchronously by _store_in().
            self._disk_caps_enforced = True
            return
        if not self._mirror.loaded:
            # The store may not have finished initialization yet. Leave this
            # eligible for the first later check after storage becomes ready.
            return
        self._mirror.enforce_caps(self.max_per_group, self.image_max_per_group)
        self._disk_caps_enforced = True

    # -- 查询 ---------------------------------------------------------------

    def check(
        self, envelope: MessageEnvelope, *, count_hit: bool = True
    ) -> DedupVerdict:
        """按内容查复读缓存。

        ``count_hit=False`` = **只读通路**（2026-10-16 新增，供测试台"模拟"用）：
        返回**与默认完全一致**的判定结果，但**既不递增命中计数、也不落盘镜像**。

        ⚠️ 为什么必须有它：模拟（只跑不执行）承诺"一切写入都不发生"，而
        ``count_hit=True`` 的这条通路在**命中**时会 ``hits+1`` 并 ``_persist_touch``
        （写 ``dedup_cache``）—— 那一处写入会让"零写入"变成假话。
        生产路径仍走默认值（照旧递增 + 落盘），**默认行为一字未改**。
        """
        if not self.enabled:
            return DedupVerdict.miss()
        self._ensure_loaded()
        # 文本与图片**共用同一套实现**（_check_in / _store_in / _forget_in），
        # 只是分别喂进不同的桶与不同的参数 —— 两份实现必然漂移，所以共用。
        return self._check_in(
            self._groups, self.ttl_seconds, self.max_hits, self._keys(envelope),
            kind=KIND_TEXT, count_hit=count_hit,
        )

    # -- 写入 ---------------------------------------------------------------

    def store(self, envelope: MessageEnvelope) -> None:
        """缓存一条**判定通过**的内容。调用方负责保证这个前提。"""
        if not self.enabled:
            return
        self._ensure_loaded()
        self._store_in(
            self._groups, self.max_per_group, self._keys(envelope), kind=KIND_TEXT
        )

    def drop(self, envelope: MessageEnvelope) -> None:
        """移除缓存项。判定违规 / 可疑时必须调用。"""
        self._forget_in(self._groups, self._keys(envelope), kind=KIND_TEXT)

    def clear(self, group_ref: str = "") -> int:
        """清空缓存（**文本 + 图片都清**），返回清除条数。

        ``group_ref`` 为空表示清全部；否则只清该群（按群键后缀匹配，
        因此多平台实例下同名群会被一起清 —— 对运营来说这更符合直觉）。

        ⚠️ 改判定依据（提示词 / 阈值 / 词表 / 图片黑名单）之后**必须**调用它，
        否则旧内容会被当成"已判过、不违规"直接略过，新依据永远不生效。
        """
        if group_ref:
            suffix = f"|{group_ref}"
            removed = 0
            for bucket_map in (self._groups, self._image_groups):
                for key in list(bucket_map):
                    if key.endswith(suffix):
                        removed += len(bucket_map.pop(key))
            # 落盘侧**同口径**清理 —— 两处口径不同会出现
            # "面板说清了这个群、实际只清了一半"（下次启动又回来了）。
            self._mirror.clear(suffix)
            return removed
        removed = sum(len(b) for b in self._groups.values())
        removed += sum(len(b) for b in self._image_groups.values())
        self._groups.clear()
        self._image_groups.clear()
        self._mirror.clear()
        return removed

    def prune_disk(self) -> int:
        """清掉盘上已过期的条目，返回删除行数（供后台维护定期调用）。

        **内存侧不动**：内存是"用到才判过期"，这是快路径该有的样子；
        而盘上那些**再也没被碰过**的老条目不会自己走 —— 它们受容量上限约束
        （不会无限涨），但"过期就该清"对它们不成立。由维护任务兜住这一块，
        让"保留期"对这张表也成立。
        """
        return self._mirror.prune_now(
            {KIND_TEXT: self.ttl_seconds, KIND_IMAGE: self.image_ttl_seconds}
        )

    # -- 图片复读（表情包刷屏）----------------------------------------------
    #
    # 为什么单独一套：图片的"内容"不在文本里。一张表情包被刷 20 次，
    # 文本指纹全是空 → 复读去重完全帮不上忙 → **20 次下载 + 20 次模型调用**。
    # 这是运营里最实在的一笔开销（用户点名的"成本重点"）。
    #
    # 指纹用**图片内容哈希**（sha256 of bytes），不用 URL ——
    # 平台 CDN 的地址每次都不同，拿 URL 做指纹等于没有指纹。
    #
    # ⚠️ **只有"纯图片消息"（没有文本）才查/写图片缓存。**
    # 同图 + 不同文字的消息必须各自送审，否则等于开了一条绕过通道：
    # 把违规文字配在一张常用表情包上，就能永远不审。

    def check_images(
        self,
        envelope: MessageEnvelope,
        image_hashes: Any,
        *,
        has_text: bool = False,
        count_hit: bool = True,
    ) -> DedupVerdict:
        """按图片内容查复读缓存。``has_text=True`` 时**一律不命中**。

        用**图片自己的** TTL 与命中上限（长 TTL），与文本互不影响。
        ``count_hit=False`` 同 :meth:`check`：只读、不递增、不落盘。
        """
        if not self.enabled or has_text:
            return DedupVerdict.miss()
        self._ensure_loaded()
        return self._check_in(
            self._image_groups,
            self.image_ttl_seconds,
            self.image_max_hits,
            self._image_key(envelope, image_hashes),
            kind=KIND_IMAGE, count_hit=count_hit,
        )

    def store_images(
        self, envelope: MessageEnvelope, image_hashes: Any, *, has_text: bool = False
    ) -> bool:
        """把"这组图判定通过"写进缓存。返回是否真的写进去了。

        同样只在 `has_text=False` 时写 —— 与 :meth:`check_images` 对称。
        口径不一致会让缓存永远命中不了（静默失效）。
        """
        if not self.enabled or has_text:
            return False
        key = self._image_key(envelope, image_hashes)
        if key is None:
            return False
        self._ensure_loaded()
        self._store_in(
            self._image_groups, self.image_max_per_group, key, kind=KIND_IMAGE
        )
        return True

    def drop_images(self, envelope: MessageEnvelope, image_hashes: Any) -> None:
        """图片判定违规 / 可疑时移除缓存 —— 防止误判被固化。"""
        self._forget_in(
            self._image_groups, self._image_key(envelope, image_hashes),
            kind=KIND_IMAGE,
        )

    def _image_key(
        self, envelope: MessageEnvelope, image_hashes: Any
    ) -> tuple[str, str] | None:
        """算出 ``(群键, 消息键)``；没有图片哈希时返回 ``None``。"""
        try:
            hashes = tuple(str(h) for h in (image_hashes or ()) if h)
        except Exception:
            return None
        if not hashes:
            return None
        group_key = f"{envelope.platform_id}|{envelope.group_ref}"
        # 排序：同一条消息里两张图的顺序不影响"是不是同一组图"
        digest = hashlib.sha256("|".join(sorted(hashes)).encode("utf-8")).hexdigest()
        return group_key, f"{group_key}|img:{digest[: self.fingerprint_len]}"

    # -- 句柄化的查询 / 写入（文本与图片共用同一套 LRU 语义）------------------
    #
    # 这一层刻意接收「桶 + TTL + 命中上限」作为参数，而不是直接读 self.* ——
    # 因为文本与图片现在各有各的 TTL/容量/上限，共用实现才能保证
    # "过期判定、LRU 顺序、命中计数"三种语义两边**完全一致**。

    def _check_in(
        self,
        buckets: dict[str, OrderedDict[str, list[Any]]],
        ttl_seconds: int,
        max_hits: int,
        keys: tuple[str, str] | None,
        *,
        kind: str = KIND_TEXT,
        count_hit: bool = True,
    ) -> DedupVerdict:
        """文本与图片共用的查询实现。

        ``count_hit=False`` = **只读**：判定结果与默认**完全一致**，但
        ``hits`` / LRU 顺序 / ``_hits_total`` / 落盘镜像**一律不动**。
        实现上刻意**只在一处**分叉（不写任何状态），避免"两份判定逻辑漂移"——
        那正是本项目反复记过的坑（同一效果两处实现 = 必然漂移）。
        """
        if keys is None:
            return DedupVerdict.miss()
        group_key, message_key = keys

        bucket = buckets.get(group_key)
        if not bucket:
            return DedupVerdict.miss()

        entry = bucket.get(message_key)
        if entry is None:
            return DedupVerdict.miss()

        stored_at, hits = float(entry[0]), int(entry[1])
        if self._expired(stored_at, ttl_seconds):
            if count_hit:
                bucket.pop(message_key, None)
                self._persist_delete(kind, group_key, message_key)
            # 过期 ⇒ 判定与默认一致（miss）；只读通路**不删**（不改任何状态）。
            return DedupVerdict.miss()

        #: 本次实际生效的命中次数（含本次）—— 只读通路只**推算**它，不写回。
        effective_hits = hits + 1
        fingerprint = message_key.rsplit("|", 1)[-1]

        # 达到命中上限 → 强制重新送审，并把计数清零。
        # 不清零的话，之后每一条都会命中上限，缓存等于失效（功能静默退化）。
        if max_hits > 0 and effective_hits >= max_hits:
            if count_hit:
                entry[1] = 0
                self._hits_total += 1
                bucket.move_to_end(message_key)
                self._persist_touch(kind, group_key, message_key, 0)
            return DedupVerdict.review_again(fingerprint, effective_hits)

        if count_hit:
            entry[1] = effective_hits
            self._hits_total += 1
            self._suppressed_total += 1
            bucket.move_to_end(message_key)
            # 命中计数也要落盘：它是"达到上限就重审"这个**安全阀**的依据 ——
            # 不落盘的话重启会把计数清零，"刷 N 次就重审"永远凑不满（静默失效）。
            self._persist_touch(kind, group_key, message_key, effective_hits)
        return DedupVerdict.suppressed(fingerprint, effective_hits)

    def _store_in(
        self,
        buckets: dict[str, OrderedDict[str, list[Any]]],
        max_per_group: int,
        keys: tuple[str, str] | None,
        *,
        kind: str = KIND_TEXT,
    ) -> None:
        if keys is None:
            return
        group_key, message_key = keys
        bucket = buckets.setdefault(group_key, OrderedDict())
        stored_at = self._now()
        bucket[message_key] = [stored_at, 0]
        bucket.move_to_end(message_key)
        # 容量上限是**兜底**的失效手段：即使 TTL 设成不过期，也不会无限增长。
        evicted: list[str] = []
        while len(bucket) > max_per_group:
            old_key, _ = bucket.popitem(last=False)
            evicted.append(old_key)
        self._persist_put(kind, group_key, message_key, stored_at)
        # 被淘汰的条目在盘上也要删掉 —— 只删内存不删盘，下次启动会"复活"，
        # 于是"容量上限"变成只在本次运行内有效（一处很隐蔽的不一致）。
        for old_key in evicted:
            self._persist_delete(kind, group_key, old_key)

    def _forget_in(
        self,
        buckets: dict[str, OrderedDict[str, list[Any]]],
        keys: tuple[str, str] | None,
        *,
        kind: str = KIND_TEXT,
    ) -> None:
        if keys is None:
            return
        group_key, message_key = keys
        bucket = buckets.get(group_key)
        if bucket:
            bucket.pop(message_key, None)
        # 无论内存里在不在，都向盘上删一次（幂等）——
        # 盘上可能留着一条"本次启动判定为已过期、因而没装进内存"的项。
        self._persist_delete(kind, group_key, message_key)

    # -- 落盘镜像（内存是快路径；镜像失败不影响去重本身）--------------------

    def _persist_put(
        self, kind: str, group_key: str, message_key: str, stored_at: float
    ) -> None:
        self._mirror.put(kind, group_key, message_key, stored_at)

    def _persist_touch(
        self, kind: str, group_key: str, message_key: str, hits: int
    ) -> None:
        self._mirror.touch(kind, group_key, message_key, hits)

    def _persist_delete(self, kind: str, group_key: str, message_key: str) -> None:
        self._mirror.delete(kind, group_key, message_key)

    # -- 状态 ---------------------------------------------------------------

    def stats(self) -> Mapping[str, Any]:
        text_total = sum(len(bucket) for bucket in self._groups.values())
        image_total = sum(len(bucket) for bucket in self._image_groups.values())
        return {
            "enabled": self.enabled,
            "groups": len(self._groups),
            "entries": text_total,
            "max_per_group": self.max_per_group,
            "ttl_minutes": self.ttl_seconds // 60,
            "max_hits": self.max_hits,
            "hits": self._hits_total,
            "suppressed": self._suppressed_total,
            #: 图片缓存**独立**的一份统计（参数与文本不同，必须分开看，
            #: 否则"到底哪边在占内存、哪边的 TTL 生效"查不出来）。
            "image": {
                "groups": len(self._image_groups),
                "entries": image_total,
                "max_per_group": self.image_max_per_group,
                "ttl_minutes": self.image_ttl_seconds // 60,
                "max_hits": self.image_max_hits,
            },
            #: 落盘状态（2026-10-09）。**必须能看出来**：
            #: "缓存到底有没有活过重启"是用户最关心的一件事，
            #: 只报内存条数的话，重启后归零看起来与"缓存本来就空"一模一样。
            "persist": dict(self._mirror.stats()),
        }

    # -- 内部 ---------------------------------------------------------------

    def _keys(self, envelope: MessageEnvelope) -> tuple[str, str] | None:
        """计算 ``(群键, 消息键)``；无法计算时返回 ``None``。

        **指纹的输入必须是"完整的送审文本"，而不是仅正文。**
        只取 ``envelope.text`` 会漏掉卡片、引用、附件文本，
        于是"同正文 + 不同卡片"的消息会撞上同一个指纹 ——
        后一条被当成复读直接放过，**等于给了一条审核绕过通道**。

        **空文本必须返回 None。** 否则所有空文本消息（纯图片、表情包、
        纯卡片）会共享同一个指纹而互相命中 —— 表现为"群里发第二张图之后，
        所有图片都不再被审核"。这是一个会静默吃掉整条审查通道的缺陷。

        **纯图片消息也必须返回 None**（2026-10-04 真机事故）：图片的"送审文本"
        只是 ``[图片] 文件名``，用**文件名**当复读指纹会——
        ① 把同一张图的重复发送拦在 ``CacheGate``（图片黑名单因此永远跑不到）；
        ② 让本该按内容哈希工作的图片复读缓存从不生效。
        图片的复读由 :meth:`check_images` / :meth:`store_images` 负责。
        """
        if _has_image(envelope) and not _user_text(envelope):
            # 纯图片（无用户正文）→ 不进文本去重，交给图片复读
            return None
        try:
            fingerprint = self.fingerprint(_subject_of(envelope))
        except Exception:
            return None
        if not fingerprint:
            return None
        group_key = f"{envelope.platform_id}|{envelope.group_ref}"
        return group_key, f"{group_key}|{fingerprint}"

    def fingerprint(self, text: str) -> str:
        """内容指纹。

        先做归一化（NFKC + 大小写折叠 + 空白折叠），这样
        「加个空格」「换个全角」不会绕过复读检测。
        """
        normalized = normalize_for_match(text or "")
        if not normalized:
            return ""
        digest = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
        return digest[: self.fingerprint_len]

    def _expired(self, stored_at: float, ttl_seconds: int | None = None) -> bool:
        """``ttl_seconds`` 省略时用文本那份；图片传入自己的 TTL。"""
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            return False
        return (self._now() - stored_at) > ttl

    def _now(self) -> float:
        if self._clock is not None:
            try:
                return float(self._clock.now())
            except Exception as exc:
                # 时钟坏了就退回墙上时钟 —— 但**必须留痕**。
                # 静默退回会让"时间轴不一致"重新变成一个查不出来的问题
                # （本项目已经因此踩过一次：历史记录刚写进去就被判过期）。
                _log.debug("[N-Guard] 注入时钟读取失败，退回墙上时钟：%s", type(exc).__name__)
        import time

        return time.time()
