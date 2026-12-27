"""群内拉黑命令 —— 「引用/直接发图，一句话拉黑某张表情包」。

用户要的是原话里的那种手感：
> 「只要引用那条消息，然后用命令拉黑，就可以很方便地限制某条表情包。」

能力边界（**先说清楚，再谈实现**）
---------------------------------
QQ 开放平台**不提供**按 ``message_id`` 反查消息的接口（见
``docs/PLATFORM-CAPABILITY.md``），被引用内容只以文本片段到达。
旧项目能做，是因为它只支持 NapCat/aiocqhttp，靠 OneBot 私有接口
``call_action("get_msg", message_id=...)`` 反查 —— 本插件走官方平台**做不到**。

因此本命令给两条路：

1. **主路径（一定可用）**：图片就在**当前这条消息**里 →
   下载 → ``sha256`` → 入黑名单。用户只要"直接发图 + 同条消息带上命令"即可。
2. **引用路径（尽力而为）**：先看本地「最近带图消息」缓存能不能按被引用消息 id
   反查出哈希；命中就入黑名单；**取不到就如实给替代指引，绝不假装成功**。

失败分类必须如实：下载失败 / 超限 / 写入未生效各有各的回复，
禁止"回了『已拉黑』但实际没写进去"。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.commands import CommandContext, argument_tokens
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import AttachmentKind
from features.quoted_image import resolve_quoted_image_url
from features.quoted_lookup import LOOKUP_STABILITY_REASON
from features.recent_images import RecentImageCache
from infra.media import sha256_hex
from infra.storage_hashes import MAX_NOTE_CHARS

_log = get_logger()

#: 发送者名只用于辨认"是谁拉黑的"。过长会挤爆存储层 200 字的备注硬上限，
#: 而存储层遇到超长备注会**拒写**；这里主动短截，保证备注一定写得进去。
_SENDER_CAP = 60

#: 下载失败的分类文案。每个代码给一句**能指导下一步**的话，而不是笼统的"失败"。
_FETCH_FAILURE: dict[str, str] = {
    "too_large": "图片超过大小上限，未能拉黑（可在控制台「设置」里调大单张图片上限）。",
    "bad_scheme": "图片地址不是 http(s)，已按安全策略拒绝。",
    "blocked_host": "图片地址指向内网地址，已按安全策略拒绝。",
    "http_error": "图片地址取不到了（可能已过期），请把图片重新发一次。",
    "network_error": "下载图片失败（网络问题），未能拉黑。",
    "timeout": "下载图片超时，未能拉黑（可稍后重试，或在控制台「设置」里调大图片下载超时）。",
    "error": "下载图片时出错，未能拉黑。",
    "empty": "下载到的图片是空的，未能拉黑。",
}

#: 写入失败的原因码 → 给群里的人一句**能指导下一步**的话。
#: 存储层会返回 ``duplicate`` / ``full`` / ``bad_hash`` / ``not_ready`` /
#: ``no_list`` / ``error``；**每一条都要有人话**，否则用户只会看到"没成功"。
_WRITE_FAILURE: dict[str, str] = {
    "full": (
        "本群的黑名单表已满（可在控制台调大「单表条目上限」，或先清理旧条目），"
        "本次未拉黑。"
    ),
    "bad_hash": "这张图算出的哈希不合法（长度不足），未拉黑。",
    "not_ready": "存储未就绪，本次未拉黑。请稍后重试或检查插件日志。",
    "no_list": "本群的图片黑名单表不存在，未拉黑。请检查插件日志。",
}

#: 无图且引用未命中时的**可操作**指引。
#: 平台能力所限，这里给的是"怎么办"，不是"失败了" —— 也不许假装成功。
_QUOTED_GUIDANCE = (
    "ℹ️ QQ 开放平台不提供被引用消息里的图片地址，我看不到那张图。\n"
    "    请把那张图片直接发出来，并在同一条消息里写上「群守卫拉黑」。\n"
    "    这条命令只把图拉进**本群**的黑名单；全局拉黑要由管理员在控制台清空。"
)


def _max_items(ctx: Any) -> int:
    """每张表的条目上限（``advanced.image_list_max_items``）。

    读不到就返回 ``0`` = **不限**：这里刻意不写死一个数字 —— 写死会让面板上的
    那项配置"看着生效、实际没有"，那是本项目查过多次的一类缺陷。
    """
    settings = getattr(ctx, "settings", None)
    getter = getattr(settings, "get_int", None)
    if not callable(getter):
        return 0
    try:
        return max(0, int(getter(keys.ADV_IMAGE_LIST_MAX_ITEMS, 0, minimum=0)))
    except Exception:  # noqa: BLE001
        return 0


def _wants_global(text: str) -> bool:
    """命令名之后的**第一个参数**是不是「全局」。

    ⚠️ 用 :func:`core.commands.argument_tokens` 而不是 ``split()[1]``
    （2026-10-06 修，与「群守卫禁言60」是同一个坑）：
    ``<@机器人> 群守卫拉黑 全局`` 里第一个 token 是那个 @ 提及，
    按位置取会把 ``群守卫拉黑`` 当成参数 ⇒ **"全局"检测不到** ⇒
    用户以为加了全局、实际只对本群生效（静默缩小了作用范围）。
    """
    tokens = argument_tokens(text, ImageBlacklistCommand.name,
                            *ImageBlacklistCommand.aliases)
    if not tokens:
        return False
    return tokens[0].strip().lower() in ("全局", "global", "all", "*")


def _make_note(ctx: CommandContext) -> str:
    sender = str(getattr(ctx.envelope, "sender_name", "") or "").strip() or "未知成员"
    note = f"由群内命令拉黑（{sender[:_SENDER_CAP]}）"
    # 兜底：即便上面被改动，也绝不让备注撞上存储层硬上限（那会静默拒写）
    return note[:MAX_NOTE_CHARS]


def _source_ref(ctx: CommandContext) -> str:
    """本群标识 = "这次拉黑动作**发生在哪个群**"（与 ``scope`` 是两回事）。

    ``scope`` 是"这条黑名单在**哪些群生效**"（可能被「全局」改成 ``*``）；
    ``source_ref`` 是"它**从哪个群来**的"。即使命令带了「全局」，来源仍是当前群。
    ★ v0.68.0 起群内命令**只能拉黑本群**（全局那档已由 `_run` 拒绝），
    所以本路径上两者是同一个值；但**仍分开记** —— 迁移进来的旧条目两者
    可能不同，面板要能分别显示。
    取不到群上下文（理论上命令只在群里跑）时返回空串 —— 那是"不知道"，
    如实留给面板显示，**不猜**。
    """
    return str(getattr(ctx.envelope, "group_ref", "") or "")


def _quoted_message_id(envelope: Any) -> str:
    """尽力取"被引用消息的标识"；取不到返回空串。

    该值由 ``core.collect_quote.parse_quoted_message_id`` 从 ``msg_elements`` 的
    引用元素里**尽力提取**，并在 ``core.validator`` 里过白名单后写入
    ``MessageEnvelope.quoted_message_id``。

    ⚠️ 能力边界（如实说明）：平台**没有**按 message_id 反查消息的接口，官方也
    **没有承诺**引用元素一定带这个标识 —— 所以它**可能恒为空**。此时命令如实给出
    "直接发图"的替代指引，绝不假装成功（见 ``docs/PLATFORM-CAPABILITY.md`` 第十节）。

    这里用 ``getattr`` 而非直接属性访问：保留对"字段缺失"的容错，
    使命令在自定义 context / 旧 envelope 上也不炸。
    """
    return str(getattr(envelope, "quoted_message_id", "") or "")


class ImageBlacklistCommand:
    """`群守卫拉黑图片` —— 把图片按哈希拉进**本群**黑名单。**仅管理员。**

    ★ v0.68.0（用户要求）：**群内不允许全局拉黑**。全局拉黑会影响所有群，
    必须由管理员在**控制台**显式确认（上传时把「生效范围」选成「所有群」）。
    """

    name = "群守卫拉黑图片"
    command_group = "图片管理"
    command_group_order = 30
    command_order = 10
    aliases = ()
    admin_only = True
    allow_attachments = True
    #: ⚠️ **保留「全局」这一类词，但执行层一律拒绝**（理由见 `_run` 里那段注释）：
    #: `arg_words` 是**识别层**判据，删掉它会让 `群守卫拉黑图片 全局` 不再被认成命令，
    #: 从而**掉进审查通道**（可能反过来触发处置）—— 那是比"拒绝"更糟的结果。
    #:
    #: ★★ 必须与 `_wants_global()` **同口径**（2026-10-21 实测踩到）：
    #: 那个函数认「全局 / global / all / *」四种写法，而这里原先只有中文 ——
    #: 于是 `群守卫拉黑图片 global` 会被判成**不是命令**、掉进送审，
    #: 执行层的拒绝**根本跑不到**（用户以为在拉黑，实际什么都没发生）。
    #: ⇒ **两边都列全；改一处必须同时改另一处。**
    arg_words = ("全局", "global", "all", "*")
    pattern = None
    help = "用法：群守卫拉黑图片 —— 把本条消息里的图片拉进**本群**黑名单（仅管理员）"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把**本条消息里的图**加进本群黑名单。用法：带上那张图（或引用它），再发这条命令。\n"
        "**只对本群生效。** 全局拉黑（所有群都生效）在群里**不允许**——\n"
        "必须由管理员在「控制台 → 图片黑名单」上传，并把「生效范围」选成「所有群」。\n"
        "黑名单按**图片内容**匹配（改文件名不影响）；\n"
        "但同一张图被压缩或裁剪后哈希会变，需要重新拉黑。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    #: ★ 不再给「全局」示例：那条路已经在执行层被拒绝（见 `_run`）。
    examples = (
        "群守卫拉黑图片",
    )
    lookup_may_be_unstable = True
    lookup_warning = (
        LOOKUP_STABILITY_REASON
        + " 结构化引用元素自带图片地址时会直接下载该附件；引用事件只有文本或文件名时，"
        "才依赖内存中的最近带图消息缓存或本地有界回查。插件重启、缓存达到 256 条"
        "上限或超过 10 分钟有效期后，缓存中的图片指纹会被淘汰。直接把图片和命令放"
        "在同一条消息中发送时使用当前附件，不依赖引用反查，稳定性更高。"
    )

    async def run(self, ctx: CommandContext) -> str:
        try:
            return await self._run(ctx)
        except Exception as exc:
            # 命令层是用户直接入口，一次异常在群里就是"机器人不理人"——绝不外泄
            _log.warning("[N-Guard] 群守卫拉黑执行异常：%s", type(exc).__name__)
            return "拉黑失败：内部错误，请检查插件日志。"

    async def _run(self, ctx: CommandContext) -> str:
        if not bool(getattr(ctx.policy, "image_blacklist_enable", True)):
            return "图片黑名单功能当前未启用（可在控制台「设置」里打开）。"

        text = str(getattr(ctx.envelope, "text", "") or "")
        want_global = _wants_global(text)
        if want_global:
            #: ★★ v0.68.0（用户要求）：**群内不允许全局拉黑图片**。
            #:
            #: 为什么"拒绝"要写在这里、而不是把「全局」从 `arg_words` 里删掉：
            #: `arg_words` 属于**识别层**（`core.commands.looks_like_command`）。
            #: 一旦这个词不再被认，`群守卫拉黑图片 全局` 会被判成"不是命令"，
            #: 转而**送进审查通道** —— 管理员发的一句话会去送审、甚至触发处置，
            #: 比"明确拒绝"糟糕得多。⇒ **保留识别，在执行层拒绝并给出下一步。**
            #:
            #: 全局拉黑的唯一入口是控制台：上传时把「生效范围」选成「所有群」
            #: （= 那张 `global_scope=1` 的表）。群内命令**只写本群那张默认表**。
            return (
                "群内不能做全局拉黑：全局拉黑会影响**所有群**，必须由管理员在控制台显式确认。\n"
                "请到「控制台 → 图片黑名单」上传这张图，把「生效范围」选成「所有群」。\n"
                "（只想拉黑本群的话，直接发「群守卫拉黑图片」不加参数即可。）"
            )
        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "")
        if not group_ref:
            return "请在群里使用本命令（全局拉黑只能在控制台操作）。"
        #: 走到这里 `want_global` 必为 False ⇒ 作用域**恒为本群**（就是 `group_ref`）。

        service = ctx.services.get("image_blacklist")
        if service is None:
            return "图片黑名单服务不可用，请检查插件日志。"

        images = [
            item
            for item in (getattr(ctx.envelope, "attachments", ()) or ())
            if item.kind == AttachmentKind.IMAGE and item.url
        ]
        if images:
            return await self._blacklist_url(ctx, service, images[0].url, group_ref)

        pair = self._from_quoted(ctx, group_ref)
        if pair:
            digest, phash = pair
            reply, in_list = await self._write(
                ctx, service, digest, group_ref,
                source="引用的图片", phash=phash,
            )
            if in_list:
                _drop_cached(ctx, group_ref)
            return reply

        # 结构化引用会直接带回被引用图片 URL；它属于本次引用目标，不依赖
        # 可能不一致的 REFIDX 或插件重启后已清空的内存缓存。
        quoted_images = [
            item
            for item in (getattr(ctx.envelope, "quoted_target_attachments", ()) or ())
            if item.kind == AttachmentKind.IMAGE and item.url
        ]
        if quoted_images:
            return await self._blacklist_url(
                ctx, service, quoted_images[0].url, group_ref, source="引用的图片"
            )

        url, reason = await resolve_quoted_image_url(ctx, group_ref)
        if url:
            return await self._blacklist_url(
                ctx, service, url, group_ref, source="引用的图片"
            )
        if reason == "ambiguous":
            return (
                "引用的图片在本地存在多条相同记录，无法确认目标，本次未拉黑。\n"
                "请把图片和「群守卫拉黑图片」放在同一条消息中发送。"
            )
        if reason == "exhausted":
            return (
                "在配置的反查范围内未找到被引用的图片，本次未拉黑。\n"
                "请把图片和「群守卫拉黑图片」放在同一条消息中发送。"
            )
        return _QUOTED_GUIDANCE

    def _from_quoted(self, ctx: CommandContext, group_ref: str) -> tuple[str, str] | None:
        """引用反查：返回 ``(精确指纹, 感知指纹)``。

        感知指纹可能是空串（当时开关没开 / 那张图指纹不稳）—— 那就只写精确哈希。
        优先用 ``lookup_pair``（能带出感知指纹）；服务端只有 ``lookup`` 时退回去，
        此时拿到的感知指纹恒为空，属**如实降级**而非静默失效。
        """
        quoted = _quoted_message_id(ctx.envelope)
        if not quoted:
            return None
        cache = ctx.services.get("recent_images")
        pair_lookup = getattr(cache, "lookup_pair", None)
        single = getattr(cache, "lookup", None)
        target = pair_lookup if callable(pair_lookup) else single
        if not callable(target):
            return None
        # 用命令自带的 now 判 TTL —— 与写入端（哈希阶段）的时间基准一致，
        # 避免"测试用固定时钟、运行用系统时钟"这类基准错配导致的假过期。
        now = float(getattr(ctx, "now", 0.0) or 0.0) or None
        found = target(
            platform_id=getattr(ctx.envelope, "platform_id", ""),
            group_ref=group_ref,
            message_id=quoted,
            now=now,
        )
        if not found:
            return None
        if isinstance(found, (tuple, list)):
            digest = str(found[0] or "")
            phash = str(found[1] or "") if len(found) > 1 else ""
            return (digest, phash) if digest else None
        return (str(found), "")

    async def _blacklist_url(
        self,
        ctx: CommandContext,
        service: Any,
        url: str,
        group_ref: str,
        *,
        source: str = "本条消息的图片",
    ) -> str:
        fetcher = ctx.services.get("media")
        if fetcher is None:
            return "素材获取服务不可用，无法下载图片。"
        policy = ctx.policy
        try:
            result = await fetcher.fetch(
                url,
                max_bytes=int(getattr(policy, "image_max_bytes", 0) or 0),
                timeout=float(getattr(policy, "image_timeout", 10.0) or 10.0),
            )
        except Exception as exc:
            return f"下载图片失败（{type(exc).__name__}），未能拉黑。"
        if not getattr(result, "ok", False):
            code = str(getattr(result, "code", "failed"))
            return _FETCH_FAILURE.get(code, "下载图片失败，未能拉黑。")
        raw = bytes(result.data)
        reply, in_list = await self._write(
            ctx, service, sha256_hex(raw), group_ref,
            source=source, phash=_phash_of(raw),
        )
        if in_list:
            _drop_cached(ctx, group_ref)
        return reply

    async def _write(
        self,
        ctx: CommandContext,
        service: Any,
        digest: str,
        group_ref: str,
        *,
        source: str,
        phash: str = "",
    ) -> tuple[str, bool]:
        """写进**本群那张默认表**。返回 ``(给群里的回复, 条目是否已在表里)``。

        第二个返回值只用于"要不要清复读缓存"：`duplicate` 也说明这张图**该被拦**，
        缓存不清的话它会继续在规则之前被拦掉（真机 2026-10-04 那个 bug）。
        """
        note = _make_note(ctx)
        source_ref = _source_ref(ctx)
        split = False
        probe_ready = getattr(service, "split_lists_ready", None)
        if callable(probe_ready):
            try:
                split = bool(await probe_ready())
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "[N-Guard] 读取分表就绪状态失败：%s", type(exc).__name__
                )
                split = False
        if split:
            return await self._write_split(
                ctx, service, digest, group_ref,
                source=source, phash=phash, note=note, source_ref=source_ref,
            )
        #: 迁移没成功（老库 / 迁移异常）⇒ 只能写旧表。
        #: 匹配那边读的是**同一个标记**、也会回退旧表，所以这条路径仍然自洽
        #: （写了能拦）。但必须留痕：否则分表功能其实没跑，看起来却一切正常。
        _log.warning(
            "[N-Guard] 图片黑名单仍是旧表模型（迁移未完成）—— 本次写入旧表"
        )
        return await self._write_legacy(
            ctx, service, digest, group_ref,
            source=source, phash=phash, note=note, source_ref=source_ref,
        )

    async def _write_split(
        self,
        ctx: CommandContext,
        service: Any,
        digest: str,
        group_ref: str,
        *,
        source: str,
        phash: str,
        note: str,
        source_ref: str,
    ) -> tuple[str, bool]:
        """分表模型的写入路径：**先确保本群那张表存在，再往里加一条**。"""
        ensure = getattr(service, "ensure_group_list", None)
        adder = getattr(service, "add_item", None)
        if not callable(ensure) or not callable(adder):
            #: 版本不一致要**如实说**，不许退回旧表：退回旧表 + 匹配读新表
            #: = 拉黑了不生效，那比明说"没做到"糟得多。
            return (
                "图片黑名单服务版本不一致（不支持分表），本次未拉黑。请更新插件后重试。",
                False,
            )
        try:
            list_id = int(await ensure(group_ref) or 0)
        except Exception as exc:  # noqa: BLE001
            return (f"创建本群黑名单表失败（{type(exc).__name__}），未拉黑。", False)
        if list_id <= 0:
            return (
                "本群的图片黑名单表创建失败（存储未就绪？），未拉黑。请检查插件日志。",
                False,
            )
        try:
            added, reason = await adder(
                list_id,
                digest,
                phash=phash,
                note=note,
                source="command",
                source_ref=source_ref,
                max_items=_max_items(ctx),
            )
        except Exception as exc:  # noqa: BLE001
            return (f"写入黑名单失败（{type(exc).__name__}），未生效。", False)
        if not added:
            if str(reason) == "duplicate":
                #: **重复不是失败**：条目已经在表里、且现在是生效状态。
                #: 回一句"已拉黑"会骗人（这次确实没写），回"失败"也会骗人
                #: （它本来是生效的）⇒ 如实说"已经有了"。
                return (
                    f"这张图已经在本群黑名单里了（{digest[:12]}…），没有重复写入。\n"
                    "它现在是生效状态；要改后果或生效范围，请到「控制台 → 图片黑名单」。",
                    True,
                )
            return (
                _WRITE_FAILURE.get(str(reason), "写入未生效，请检查插件日志。"),
                False,
            )
        #: 如实说清楚这次"相似比对"到底装上没有 —— 用户最在意的就是
        #: "换个人发同一张图还算不算数"，含糊其辞等于埋坑。
        extra = (
            "已同时记录感知指纹，同一张图被平台重新编码 / 换账号上传也能命中。"
            if phash
            else "（本次未记录感知指纹：仅凭精确哈希匹配，重新编码后会漏。"
                 "若想覆盖，请在控制台开启「图片感知哈希」。）"
        )
        return (
            f"✅ 已拉黑{source}：{digest[:12]}…（写入本群的黑名单表）\n"
            f"以后同样的图片在本群出现会被直接判违规并处置。{extra}",
            True,
        )

    async def _write_legacy(
        self,
        ctx: CommandContext,
        service: Any,
        digest: str,
        group_ref: str,
        *,
        source: str,
        phash: str,
        note: str,
        source_ref: str,
    ) -> tuple[str, bool]:
        """**升级前的单表模型**：`service.add(scope=本群)`。

        只在迁移没成功的库上走这条路（此时匹配也会回退旧表，两边一致）。
        保留它而不是删掉：删了的话老库升级那一刻会**完全失去拉黑能力**。
        """
        scope = group_ref
        try:
            added = bool(
                await service.add(
                    digest, scope=scope, note=note, phash=phash, source_ref=source_ref
                )
            )
        except TypeError:
            # 服务层签名较旧：可能没有 ``source_ref``，也可能连 ``phash`` 都没有 ——
            # **逐级降级**，每降一级都留痕（不静默）。
            _log.warning(
                "[N-Guard] 黑名单服务不支持 source_ref（签名较旧）—— 本次不记录来源群"
            )
            try:
                added = bool(await service.add(digest, scope=scope, note=note, phash=phash))
            except TypeError:
                # 老签名（没有 phash 形参）—— 退回只写精确哈希，**不让命令整个失败**，
                # 但要在日志里留痕：否则"换账号发同一张图还是能过"会被当成玄学。
                _log.warning("[N-Guard] 黑名单写入端不支持感知指纹（签名较旧），本条只按精确哈希")
                phash = ""
                try:
                    added = bool(await service.add(digest, scope=scope, note=note))
                except Exception as exc:
                    return (f"写入黑名单失败（{type(exc).__name__}），未生效。", False)
            except Exception as exc:
                return (f"写入黑名单失败（{type(exc).__name__}），未生效。", False)
        except Exception as exc:
            return (f"写入黑名单失败（{type(exc).__name__}），未生效。", False)
        if not added:
            # 禁止假成功：add 说没写进去，就不能回"已拉黑"
            return "写入未生效（存储未就绪或哈希被拒绝），请检查插件日志。", False
        where = "本群（旧表模型）"
        # 如实说清楚这次"相似比对"到底装上没有 —— 用户最在意的就是
        # "换个人发同一张图还算不算数"，含糊其辞等于埋坑。
        extra = (
            "已同时记录感知指纹，同一张图被平台重新编码 / 换账号上传也能命中。"
            if phash
            else "（本次未记录感知指纹：仅凭精确哈希匹配，重新编码后会漏。"
                 "若想覆盖，请在控制台开启「图片感知哈希」。）"
        )
        return (
            f"✅ 已拉黑{source}：{digest[:12]}…（作用于{where}）\n"
            f"以后同样的图片出现会被直接判违规并处置。{extra}",
            True,
        )


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def _phash_of(raw: bytes) -> str:
    """顺手算一下感知指纹；不可用 / 不可靠时返回空串（**如实降级，不抛异常**）。

    之所以"顺手"就做：拉黑命令是**低频**操作（人工触发），这里多花几毫秒
    完全无所谓；而少写一个指纹，代价是以后"换账号发同一张图"漏掉 —— 那正是
    用户报的 bug。所以默认算，只有客观做不到时才不写。

    返回空串的三种情形：缺 Pillow / 解码失败 / 该图指纹被判为不可靠
    （低信息量图，见 ``infra/perceptual.py`` 的实测说明）。
    """
    try:
        from infra import perceptual

        probe, stability = perceptual.analyze(raw)
    except Exception:
        return ""
    if not probe or stability > perceptual.DEFAULT_MAX_UNSTABLE:
        return ""
    return probe


def provide(ctx: FeatureContext) -> None:
    ctx.provide("recent_images", _build_recent_images)


def _build_recent_images(_services: Mapping[str, Any]) -> RecentImageCache:
    # 上限与 TTL 用模块常量（见 recent_images.py 的取值理由），
    # 不做成配置项 —— 纯内存的尽力兜底，可配只会堆复杂度。
    return RecentImageCache()


async def _log_startup(services: Mapping[str, Any]) -> None:
    cache = services.get("recent_images")
    getter = getattr(cache, "stats", None)
    if callable(getter):
        _log.info("[N-Guard] 最近带图缓存就绪：%s", getter())


def install(ctx: FeatureContext) -> None:
    ctx.on_startup("recent_images", _log_startup)
    ctx.add_command(ImageBlacklistCommand())


IMAGE_COMMAND_FEATURE = FeatureSpec(
    name="image_command",
    provide=provide,
    install=install,
    description="群内拉黑：按哈希把图片拉进**本群**黑名单（直接发图 + 同条命令）",
)


__all__ = [
    "IMAGE_COMMAND_FEATURE",
    "ImageBlacklistCommand",
    "install",
    "provide",
]


def _drop_cached(ctx: Any, scope: str) -> None:
    """拉黑成功之后**自动清掉本群复读缓存**。

    为什么必须做（真机 2026-10-04）：那张图在拉黑之前已经被判过"不违规"并缓存，
    于是再发同样的图会被 ``CacheGate`` **在 image_blacklist 规则之前**拦下 ——
    黑名单**根本没机会跑**，用户看到的就是"拉黑不起作用"。
    （日志证据：拉黑成功后紧接着两条 `dedup_hit:<同一个指纹>`。）

    只清**本群**：群内命令的作用域恒为"本群"（全局拉黑只能在控制台做，
    见 `_run` 里的拒绝），而清缓存是破坏性的，不该因为一次本群拉黑就把所有群抹掉。
    """
    dedup = ctx.services.get("dedup")
    if dedup is None:
        return
    try:
        dedup.clear(str(scope or ""))
    except Exception as exc:
        # 清缓存失败**不回滚拉黑**（黑名单本身是有效的），但必须留痕。
        _log.warning("[N-Guard] 拉黑后清除复读缓存失败：%s", type(exc).__name__)
