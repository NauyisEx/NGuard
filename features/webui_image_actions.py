"""面板的**图片黑名单写操作** —— 直接上传拉黑 / 按前缀移除。

从 ``features/webui_actions.py`` 拆出（那支贴着 400 行预算，再塞三个 handler 会超）。
拆分边界按「**图片素材**」划：本模块只管图片哈希黑名单的两件事，
不碰词表、绑定与设置。

为什么这里对输入**零信任**
--------------------------
面板上传的是**管理员自己给的图**，但"管理员"不等于"输入可信"：
面板接口是网络入口，任何人都能构造请求过来。所以：

* ``image`` 必须是合法 base64（解不出来即拒），不接受"看起来像图片"就放行；
* 体积必须在**解码之前**先按字符串长度设闸门，解码后再按真实字节数复核 ——
  只判"解码后"等于让攻击者用一个请求就把内存吃光（base64 解码会放大约 1.75×）；
* ``scope`` 必须是我们认得的形状，不接受任意字符串；
* ``note`` 必须非空 —— 界面写着"必填"，接口就不能收空值。

**刻意不做 Pillow 准入校验**：这里做的是"把已知哈希加进黑名单"，
不是图片审核 —— 哈希一致性才是关键。要防"传的其实不是图"是另一件事
（那应该由图语义审查负责），在这里夹带只会让这条链更脆。

⚠️ 2026-10-04 补充：写入时**会**顺便算一次感知指纹（pHash），但那不是准入校验 ——
算不出（缺 Pillow / 解码失败 / 该图指纹被判为不可靠）就**如实退回精确哈希**，
条目照写，并把原因回在 ``phash_note`` 里。降级 ≠ 失败，这里从不因 Pillow 的结论拒请求。

方法名为什么要"两个候选"
------------------------
服务层 ``image_blacklist``（:class:`infra.imagecache.ImageBlacklist`）的方法叫
``add`` / ``remove`` / ``entries``，而底层存储叫 ``add_image_hash`` /
``remove_image_hash`` / ``list_image_hashes``。两者签名一致，这里按顺序取第一个
可用的，既能跑真实服务，也能直接对存储 —— 并且不会因为换了一层而静默失效。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any, Callable, Mapping

from core.log import get_logger
from features.cache_feature import drop_dedup_cache
from features.webui_io import json_body, json_err, json_ok, merge_payload
from infra.imagecache import DEFAULT_MIN_PREFIX
from infra.storage_hashes import MAX_NOTE_CHARS

_log = get_logger()

#: 上传图片的**字节上限**。
#:
#: 为什么是 8MB：现代手机截图/原图常在 2–5MB，面板上传又常常不做压缩，
#: 8MB 给足余量；同时它把单请求的内存占用压在两位数 MB 以内。
#: 项目里**没有** ``keys.ADV_MEDIA_MAX_BYTES`` 这个键（只有约束"下载"的
#: ``ADV_IMAGE_MAX_MB``，语义完全不同），所以这里用显式常量，
#: 而不是偷偷读一个含义不对的配置项。
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_MB = MAX_UPLOAD_BYTES // (1024 * 1024)

#: base64 是 **4 字符编码 3 字节**，所以允许的最大字符数 = ``ceil(字节数/3)*4``。
#: 只额外放宽 4KB：粘贴进来的换行/空格是"合法排版噪声"，剥离前要按长度判断，
#: 得给它们留一点余量；但**余量必须封顶**，否则"放宽"会退化成"没有上限"，
#: 攻击者又能塞一个 1GB 的串。`MAX_NOTE_CHARS` 从存储层引入 —— 落盘方才是
#: 权威上限，入口与存储引用同一个常量。
_B64_BYTES_PER_GROUP = 3
_B64_CHARS_PER_GROUP = 4
_B64_WHITESPACE_MARGIN = 4096
MAX_UPLOAD_B64_CHARS = (
    (MAX_UPLOAD_BYTES + _B64_BYTES_PER_GROUP - 1) // _B64_BYTES_PER_GROUP
) * _B64_CHARS_PER_GROUP + _B64_WHITESPACE_MARGIN

#: 作用域形状：``*``（全局）或一段不含空白/逗号的标识（群 ref 就是这种）。
_SCOPE_RE = re.compile(r"^[A-Za-z0-9_.:+-]{1,128}$")
#: 移除用的前缀：8–64 位十六进制。下限直接取 ``DEFAULT_MIN_PREFIX``，
#: 与存储层兜底是**同一个常量**（不给 8 写第二个字面量）。
_HASH_PREFIX_RE = re.compile(rf"^[0-9a-fA-F]{{{DEFAULT_MIN_PREFIX},64}}$")
#: 探测 base64 串里是否夹带空白（换行/空格）—— 只在确有空白时才做剥离复制。
_WS_RE = re.compile(r"\s")


def _extract_payload(image: Any) -> str | None:
    """从 ``data:<mime>;base64,<payload>`` 或裸 base64 中取出 **base64 载荷**。

    只做形状判断，**不解码** —— 解码放在尺寸闸门之后。
    形状不对返回 ``None``。
    """
    text = str(image or "").strip()
    if not text:
        return None
    if text[:5].lower() == "data:":
        # 只认 ``data:<mime>;base64,<payload>`` 形式。
        # 少了 ``;base64`` 的 data URI 是**百分号编码**语义（例如
        # ``data:image/png,%89PNG...``），把它当 base64 解是错的 ——
        # 与其猜，不如明确拒绝。
        head, sep, tail = text.partition(",")
        if not sep or ";base64" not in head.lower():
            return None
        return tail
    return text


def _strip_b64_whitespace(payload: str) -> str:
    """去掉粘贴带来的换行/空格（它们是排版噪声，不是非法字符）。

    ``"".join(payload.split())`` 会**整串复制**一份；只有在确实含空白时才做。
    不含空白时原样返回，避免无谓地把内存占用翻倍。
    """
    if not _WS_RE.search(payload):
        return payload
    return "".join(payload.split())


def _decode_b64(payload: str) -> bytes | None:
    """把 base64 载荷解成字节；失败返回 ``None``。

    ``validate=True`` 很关键：它拒绝任何非 base64 字符，而不是"尽力猜"。
    我们要的是"要么是真 base64，要么明确拒绝"，不是"看起来差不多就放行"。
    """
    if not payload:
        return None
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw or None


def _normalize_scope(raw: Any) -> str | None:
    """作用域：缺省/空/``*`` → 全局 ``*``；否则必须像群标识。非法返回 ``None``。"""
    token = str(raw or "").strip()
    if not token or token == "*":
        return "*"
    return token if _SCOPE_RE.match(token) else None


def _resolve(service: Any, *names: str) -> Callable[..., Any] | None:
    """按候选方法名取第一个可用方法（服务层与存储层命名不同）。"""
    for name in names:
        method = getattr(service, name, None)
        if callable(method):
            return method
    return None


async def _split_ready(service: Any) -> bool:
    """是否走分表模型。**判据必须与匹配层同源**（同一个 kv 标记）。

    两处各判一次、判法不一致 ⇒ 写进新表、匹配读旧表 ⇒ **拉黑了不生效**，
    而且两边都不报错。
    """
    probe = getattr(service, "split_lists_ready", None)
    if not callable(probe):
        return False
    try:
        return bool(await probe())
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 读取分表就绪状态失败：%s", type(exc).__name__)
        return False


async def _target_list(service: Any, scope: str, *, create: bool) -> int:
    """把面板的 ``scope``（``*`` 或群标识）翻译成"哪张表"的 id。

    ``create=False`` 用于删除路径：只查不建，避免给没配过的群建空表。
    """
    if not create:
        fn = getattr(service, "list_id_for_scope", None)
        if not callable(fn):
            return 0
        try:
            return int(await fn(scope) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 查找目标表失败：%s", type(exc).__name__)
            return 0
    if scope == "*":
        fn = getattr(service, "ensure_global_list", None)
        args: tuple = ()
    else:
        fn = getattr(service, "ensure_group_list", None)
        args = (scope,)
    if not callable(fn):
        return 0
    try:
        return int(await fn(*args) or 0)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 解析目标表失败：%s", type(exc).__name__)
        return 0


async def _write_entry(
    service: Any, digest: str, *, scope: str, note: str, phash: str
) -> tuple[bool, bool, str, Any]:
    """写一条进**该走的模型**。返回 ``(是否新增, 是否本来就有, phash 备注, 错误响应)``。

    四件事分开报：``added`` 是"这次真写了一行"、``reused`` 是"本来就在里面"，
    两者都不能含糊 —— 只回一个 ok，用户分不清"刚加上"还是"早就有"。
    """
    if await _split_ready(service):
        adder = getattr(service, "add_item", None)
        if not callable(adder):
            return False, False, "", json_err(
                "图片黑名单服务版本不一致（不支持分表），本次未写入。请更新插件后重试。",
                503,
            )
        list_id = await _target_list(service, scope, create=True)
        if list_id <= 0:
            return False, False, "", json_err("没能确定要写入哪张表（存储未就绪？）", 503)
        try:
            ok, reason = await adder(
                list_id, digest, phash=phash, note=note,
                source="panel", source_ref=scope,
            )
        except Exception as exc:  # noqa: BLE001
            return False, False, "", json_err(f"写入失败：{type(exc).__name__}", 503)
        if ok:
            return True, False, "", None
        if str(reason) == "duplicate":
            #: **重复不是失败**：这条一直在生效，如实说"已经有了"。
            return False, True, "", None
        if str(reason) == "full":
            return False, False, "", json_err(
                "这张表已满（可在控制台调大「单表条目上限」，或先清理旧条目）", 409
            )
        if str(reason) == "bad_hash":
            return False, False, "", json_err("图片哈希不合法（长度不足）", 400)
        return False, False, "", json_err("写入未生效（存储未就绪？）", 503)

    # 旧表模型（迁移没成功）：只能写旧表 —— 匹配读同一个标记、也会回退旧表。
    legacy = _resolve(service, "add_image_hash", "add")
    if legacy is None:
        return False, False, "", json_err("图片黑名单写入不可用", 503)
    try:
        return bool(await legacy(digest, scope=scope, note=note, phash=phash)), False, "", None
    except TypeError:
        _log.warning(
            "[N-Guard] 黑名单写入端不支持感知指纹（签名较旧），本条只按精确哈希"
        )
        try:
            return bool(await legacy(digest, scope=scope, note=note)), False, "unsupported", None
        except Exception as exc:  # noqa: BLE001
            return False, False, "", json_err(f"写入失败：{type(exc).__name__}", 503)
    except Exception as exc:  # noqa: BLE001
        return False, False, "", json_err(f"写入失败：{type(exc).__name__}", 503)


def build_image_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造图片黑名单的两个写 handler（路由名 → 协程函数）。"""

    def _service(name: str) -> Any:
        return services.get(name)

    def _missing(what: str, status: int = 503) -> Any:
        return json_err(f"{what} 不可用（可能未装配或存储未初始化）", status)

    def _drop_stale_cache(scope: str) -> None:
        """黑名单变更后**清掉过期的复读缓存**。``scope="*"`` 表示清全部。

        为什么面板这条路**必须**清（2026-10-04 真机缺口）
        -------------------------------------------------
        图片黑名单是**判定依据**之一。一张图如果在被拉黑之前已经判过"通过"并进了
        复读缓存，那么它再次出现时会在 ``image_blacklist`` 规则**之前**被缓存命中
        短路掉（``ImageRepeatStage`` 注册在 ``vision_prepare`` 之前，命中即
        ``StageResult.stop``）—— **黑名单规则永远跑不到**，用户看到的就是
        "拉黑不起作用"。

        群内命令「群守卫拉黑」早就修过这一点（``image_command_feature._drop_cached``），
        但**面板的 images/add 与 images/remove 两条路口此前漏接了** ——
        与 v0.34.0 修的"词表写入没清缓存"是同一个毛病：**改了判定依据却没清缓存**。

        清缓存失败**不回滚黑名单变更**（黑名单本身有效），但 ``drop_dedup_cache``
        内部会留痕，不会静默。
        """
        drop_dedup_cache(services, "" if scope == "*" else scope)

    async def _existing(service: Any) -> list[Mapping[str, Any]]:
        """读现有条目，用于如实判断"是不是覆盖了同一条"。读不到按"无重复"处理。"""
        lister = _resolve(service, "entries", "list_image_hashes")
        if lister is None:
            return []
        try:
            return list(await lister(group_ref=""))
        except Exception as exc:
            _log.warning(
                "[N-Guard] 读取图片黑名单失败（按无重复处理）：%s", type(exc).__name__
            )
            return []

    async def images_add(**kw: Any) -> Any:
        """上传一张图/表情 → 把它的 sha256 加进黑名单。"""
        service = _service("image_blacklist")
        if service is None:
            return _missing("图片黑名单")
        data = merge_payload(await json_body(default={}), kw)

        payload = _extract_payload(data.get("image"))
        if payload is None:
            # 这里**必须**在调用存储之前返回 —— 非法输入绝不能写进去
            return json_err("图片数据不是合法的 base64", 400)
        # ★ 前置尺寸闸门：在 base64 解码**之前**按字符串长度拒绝。
        # b64decode 会把 4 字符解成 3 字节，解码过程本身还会额外分配内存
        # （实测放大 ~1.75×：40MB 输入 → 70MB 峰值）。先解码再判断，等于
        # 让攻击者用一个请求就把内存吃光。这里在**剥离空白之前**判断：
        # 剥离只会让串变短、不会变长，所以按原始长度拒绝是安全的。
        if len(payload) > MAX_UPLOAD_B64_CHARS:
            return json_err(f"图片太大（上限 {MAX_UPLOAD_MB} MB），请先压缩", 400)
        raw = _decode_b64(_strip_b64_whitespace(payload))
        if raw is None:
            return json_err("图片数据不是合法的 base64", 400)
        # 纵深防御：前置闸门是按长度估算的，padding/空白会让实际字节数略少于
        # 估算值；这里再按**真实字节数**复核一次，确保"恰好上限"能过、
        # "上限 + 1 字节"被挡。
        if len(raw) > MAX_UPLOAD_BYTES:
            return json_err(f"图片太大（上限 {MAX_UPLOAD_MB} MB），请先压缩", 400)
        scope = _normalize_scope(data.get("scope"))
        if scope is None:
            return json_err("scope 只能是 *（全局）或群标识", 400)
        note = str(data.get("note") or "").strip()
        if not note:
            # 界面把备注标成"必填"，接口就不该收空值 —— 说一套做一套会让
            # 前端校验形同虚设；而且没有备注的黑名单条目在面板上无法辨认，
            # 运维不敢删，等于变相的死数据。
            return json_err("备注不能为空：以后要靠它认出这条是谁加的", 400)
        if len(note) > MAX_NOTE_CHARS:
            return json_err(f"备注太长（上限 {MAX_NOTE_CHARS} 字），请精简后再提交", 400)

        digest = hashlib.sha256(raw).hexdigest()
        reused = any(
            str(entry.get("hash") or "").lower() == digest
            and str(entry.get("scope") or "") == scope
            for entry in await _existing(service)
        )

        # 一并算出**感知指纹**，这样以后"同一张图换账号发 / 被平台重新编码"
        # 也能命中 —— 那些情况下字节不同，只靠 sha256 永远对不上。
        #
        # ⚠️ 这里做 Pillow 校验而**不是**"校验它是不是图片再放行"：
        # 算出指纹是副产品，算不出（缺 Pillow / 解码失败 / 指纹不稳）就
        # **如实退回精确哈希**，条照写 —— 那是降级，不是失败。
        # 模块开头那句"刻意不做 Pillow 校验"讲的仍然是**准入判断**，
        # 与本处不冲突：本处不因 Pillow 的结论拒绝任何请求。
        phash = ""
        phash_note = ""
        try:
            from infra import perceptual

            if not perceptual.available():
                phash_note = "missing_pillow"
            else:
                probe, stability = perceptual.analyze(raw)
                if not probe:
                    phash_note = "unreadable"
                elif stability > perceptual.DEFAULT_MAX_UNSTABLE:
                    # 低信息量图（纯色/大片纯色+矩形）的感知指纹本质不可靠：
                    # 它的不同转码之间能差 60+ 位，而两张不同的纯色图只差十几位。
                    # 与其给一个会误判的指纹，不如**不写**并说清楚。
                    phash_note = "unstable"
                else:
                    phash = probe
        except Exception as exc:
            phash_note = f"error:{type(exc).__name__}"
            _log.warning("[N-Guard] 计算感知指纹失败（本条只按精确哈希）：%s", type(exc).__name__)

        # ★ v0.68.0：**分派到该走的模型**（分表 / 旧表）。
        # 这一步比它看起来重要：W2 之后匹配只读新表，这里若仍写旧表，
        # 管理员在控制台拉黑的图会**从此不再被拦截**，而接口一路回成功。
        added, reused_now, phash_note2, failed = await _write_entry(
            service, digest, scope=scope, note=note, phash=phash
        )
        if failed is not None:
            return failed
        if phash_note2:
            phash_note = phash_note2
        reused = reused or reused_now
        # 黑名单变了 = 判定依据变了 → 清掉过期的复读缓存（否则拉黑不生效）。
        _drop_stale_cache(scope)
        # 如实回报：added 直接来自写入结果；reused 说明"覆盖了同一条"；
        # phash 说明"相似比对这一轨到底有没有装上"—— 都不是猜的。
        return json_ok(
            {
                "added": added,
                "hash_short": digest[:12],
                "bytes": len(raw),
                "reused": reused,
                "phash_short": phash[:12],
                "phash_note": phash_note,
            }
        )

    async def images_remove(**kw: Any) -> Any:
        """按**前缀**从黑名单移除（前缀匹配，便于一次清掉一族图片）。"""
        service = _service("image_blacklist")
        if service is None:
            return _missing("图片黑名单")
        data = merge_payload(await json_body(default={}), kw)
        prefix = str(data.get("hash_short") or "").strip().lower()
        if not _HASH_PREFIX_RE.match(prefix):
            # 过短/非十六进制的前缀会误伤一大片，当场拒掉比事后排查好。
            # 存储层还有一道同样的兜底（挡住绕过 handler 的直接调用）。
            return json_err(
                f"hash_short 必须是 {DEFAULT_MIN_PREFIX}–64 位十六进制", 400
            )
        scope = _normalize_scope(data.get("scope"))
        if scope is None:
            return json_err("scope 只能是 *（全局）或群标识", 400)
        if await _split_ready(service):
            list_id = await _target_list(service, scope, create=False)
            if list_id <= 0:
                #: 这张表还没建 ⇒ 本来就没有可删的。**如实回 0**（禁止假成功），
                #: 也不因为一次删除就给这个群建一张空表。
                _drop_stale_cache(scope)
                return json_ok({"removed": 0, "note": "这张表还不存在"})
            remover = getattr(service, "remove_items_by_prefix", None)
            if not callable(remover):
                return _missing("图片黑名单移除")
            try:
                removed = int(await remover(list_id, prefix) or 0)
            except Exception as exc:
                return json_err(f"移除失败：{type(exc).__name__}", 503)
        else:
            remover = _resolve(service, "remove_image_hash", "remove")
            if remover is None:
                return _missing("图片黑名单移除")
            try:
                removed = int(await remover(prefix, scope=scope))
            except Exception as exc:
                return json_err(f"移除失败：{type(exc).__name__}", 503)
        # 解除拉黑同样是"判定依据变了" → 清缓存（旧 PASS 记录不该继续盖住新判断）。
        _drop_stale_cache(scope)
        # 如实回报条数：0 就是 0（禁止假成功）
        return json_ok({"removed": removed})

    return {"images/add": images_add, "images/remove": images_remove}


__all__ = ["MAX_UPLOAD_BYTES", "build_image_handlers"]
