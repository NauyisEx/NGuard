"""测试面板（自检台）—— 拿一条消息跑完整判定，把**送给模型的一切**摊开给你看。

用户要的原话
------------
> 「再加一个测试面板，方便我测试某条消息会不会被审核。
>   测试面板要完整显示传给大模型的所有字段和收到的回复。」

两种模式（``mode``），别再混为一谈
----------------------------------
* ``mode="judge"``（缺省，**行为逐字段与旧版一致**）：只判定。它**刻意绕过**
  范围门 / 豁免门 / 未配置门（``GuardPipeline._dispatch`` 里 ``selftest`` 直接
  返回 ``REVIEW``），否则"我想测一条内容"就得先把它发到群里。
  ⇒ 它回答的是「这条**内容**会不会被判违规」，**不**回答「这条消息会不会被处理」。
* ``mode="policy"``：**模拟**。门**照跑**（范围/豁免/未配置/命令/去重都参与），
  因而能回答「这条消息**从某个群进来**会被哪道门拦下、放行后会被怎么处置」；
  但一切写入与处置都不发生（``simulate=True``，见
  :attr:`core.context.ReviewContext.simulate`）。
  ⚠️ 唯一被刻意跳过的门是**实例范围门**（``PlatformScopeGate``）—— 探针用的是
  我们自己编的占位实例标识，拿它判"实例启用了没有"必然得出误导性结论
  （该跳过会记进 diagnostics，可见）。

半句话的差别会让人得出完全相反的结论，所以界面上要写清楚。

安全前提（**已在代码里核实，不是假设**）
--------------------------------------
* ``ReviewContext.should_act`` / ``should_record`` 在自检**与模拟**时都返回 ``False``，
  而 ``ActStage.run`` 第一行就是 ``if not context.should_act: return`` ——
  **绝不撤回、绝不禁言、绝不发邮件、也不落记录**；
* 送审留痕走 :mod:`core.rules.llm_trace` 的 contextvar：**只有这条链路**能看到，
  同时涌入的真实群消息不会被记进来（否则会把群里的真话显示到面板上）。

判定结果**不进缓存、不计入统计** —— 自检是"试算"，不是真实流量。

"零写入"的**准确边界**（别把它读成"运行时一丁点状态都没动"）
--------------------------------------------------------
两种模式都保证 **DB 零写入**：``violations`` / ``raw_messages`` /
``group_members`` / ``action_evidence`` / ``dedup_cache`` 一行都不写
（对应短路点见 ``ReviewContext.should_*``、``features.raw_feature.RawArchiveStage``、
``core.pipeline.handle`` 的名录记账、``features.cache_feature``、
``core.dispatch.CacheGate`` 的只读通路、``core.preempt`` 的模拟闸门）。

⚠️ 还有两件事要说清（都是"模拟"这个形态本身的边界，刻意如此）：
* **事件去重门在模拟下被跳过**：探针 ``message_id`` 恒为 ``"SELFTEST"``、
  ``platform_id`` 恒为 ``"SELFTEST-PLATFORM"`` ⇒ 本门的键（``platform_id|message_id``）
  **每次都相同**。若不跳过，第二次起的模拟会**自己撞自己**、被误报成
  ``duplicate_event``（换文案也没用），与"这条从某群进来会怎样"完全无关。
  因此 ``core.dispatch.EventDedupGate`` 在 ``simulate`` 时**不表态并记账**
  （``gate:event_dedup:skipped:simulate``）；生产与 judge 路径**不受影响**。
* ``core.history_sink.remember_message`` 会把探针记进**内存**上下文历史 —— **无 DB 写**。
"""

from __future__ import annotations

import time
from dataclasses import asdict
import pathlib
from typing import Any, Mapping

from core import review_defaults as defaults
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import RawInbound
from core.rules import llm_trace
from features.webui_io import json_err

_log = get_logger()

SELFTEST_CONFIG_KEYS: tuple[str, ...] = ()

#: 被测文本的长度上限（与送审口径一致：再长也会被采集层截断）。
MAX_TEXT_CHARS = defaults.TEXT_CHARS

#: 群标识的长度上限（零信任：它来自面板输入，不是可信数据）。
MAX_GROUP_REF_CHARS = 128

#: 自检时用的**占位**发送者标识。刻意用一个明显的假值：
#: 万一它出现在任何记录里，一眼就能看出这是测试数据。
PROBE_SENDER_REF = "SELFTEST-PROBE"

#: 自检时用的**占位**平台实例标识。同上的思路。
#:
#: ⚠️ 它**必须非空** —— 入站零信任校验要求 ``platform_id`` 非空（它是身份的一部分），
#: 留空串会被 ``invalid:platform_id`` 拒掉，表现为"自检接口通了但什么都没判"。
#: 真机上就是这么发现的，所以下面专门有一条测试：探针信封必须能过**真实校验器**。
PROBE_PLATFORM_ID = "SELFTEST-PLATFORM"

#: 自检时用的占位群标识（没指定群时）。
PROBE_GROUP_REF = "SELFTEST-GROUP"

#: 两种模式。``judge`` = 只判定（缺省，旧行为）；``policy`` = 模拟跑完整策略。
MODE_JUDGE = "judge"
MODE_POLICY = "policy"
MODES: tuple[str, ...] = (MODE_JUDGE, MODE_POLICY)
#: 测试台覆盖默认附件数量和生产单图大小，另有独立的请求总体积限制。
MAX_TEST_IMAGES = defaults.ATTACHMENTS
MAX_TEST_IMAGE_BYTES = defaults.IMAGE_MB * 1024 * 1024

#: 一次请求里所有图片的字节上限（base64 前）。超过直接拒绝，**不"尽力读一半"**。
MAX_TEST_IMAGES_TOTAL_BYTES = 20 * 1024 * 1024

#: 允许的图片类型 → 落盘扩展名。**只认这几种**（与 ``vision_supported_formats`` 的常见档一致）。
TEST_IMAGE_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


#: 临时文件前缀 —— 清理时只删**我们自己**的文件（不碰 AstrBot 的 `media_image_*`）。
_TEMP_PREFIX = "nguard_selftest_"


def _temp_root(services: Mapping[str, Any]) -> "pathlib.Path | None":
    """上传落到哪个目录：与 `infra.media_local.local_roots_for` **同一处推导**。

    不新造可配项 —— 允许读哪些目录是安全边界（见 media_local 模块头）。
    """
    from infra.media_local import local_roots_for

    data_dir = services.get("data_dir")
    if data_dir is None:
        return None
    roots = local_roots_for(data_dir)
    if not roots:
        return None
    root = pathlib.Path(roots[0])
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return root if root.is_dir() else None


def stage_uploads(
    services: Mapping[str, Any], images: Any
) -> tuple[list[dict[str, Any]], list[str], list["pathlib.Path"]]:
    """把面板传来的图片落到 temp，返回 ``(附件列表, 错误说明, 待删文件)``。

    ``images`` 形如 ``[{"filename": ..., "content_type": ..., "data_base64": ...}]``
    （也接受纯 base64 字符串，便于 curl 调试）。

    ⚠️ 三条硬边界：
    1. **类型白名单**（`TEST_IMAGE_TYPES`）—— 不做"看扩展名猜"；
    2. **每张与总量都有上限**，超了**明确拒绝**并说清超了多少；
    3. **魔数校验**：前几个字节必须像图片（防止把任意文件改名成 .jpg 喂进链路）。
       解码是否成功仍由生产的 `normalize_image_bytes` 兜底（它失败会保留原字节继续送审）。
    """
    import base64
    import binascii
    import secrets

    errors: list[str] = []
    attachments: list[dict[str, Any]] = []
    staged: list["pathlib.Path"] = []
    if not images:
        return attachments, errors, staged
    if not isinstance(images, (list, tuple)):
        return attachments, ["images 必须是数组"], staged
    if len(images) > MAX_TEST_IMAGES:
        return attachments, [f"一次最多测 {MAX_TEST_IMAGES} 张图（收到 {len(images)} 张）"], staged

    root = _temp_root(services)
    if root is None:
        return attachments, ["找不到可写的临时目录（data/temp）——图片测试不可用"], staged

    total = 0
    for index, item in enumerate(images, 1):
        raw_b64 = ""
        content_type = ""
        filename = ""
        if isinstance(item, str):
            raw_b64 = item
        elif isinstance(item, Mapping):
            raw_b64 = str(item.get("data_base64") or "")
            content_type = str(item.get("content_type") or "").strip().lower()
            filename = str(item.get("filename") or "")
        if not raw_b64:
            errors.append(f"第 {index} 张：没有 data_base64")
            continue
        #: 去掉 `data:image/png;base64,` 前缀（面板可能带、也可能不带）。
        if raw_b64.startswith("data:") and "," in raw_b64:
            head, raw_b64 = raw_b64.split(",", 1)
            if not content_type and ";" in head:
                content_type = head[5:].split(";", 1)[0].strip().lower()
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError):
            errors.append(f"第 {index} 张：base64 解不开（可能被截断）")
            continue
        if not data:
            errors.append(f"第 {index} 张：解码后是空内容")
            continue
        if len(data) > MAX_TEST_IMAGE_BYTES:
            errors.append(
                f"第 {index} 张：{len(data) / 1048576:.1f}MB 超过单张上限 "
                f"{MAX_TEST_IMAGE_BYTES // 1048576}MB"
            )
            continue
        total += len(data)
        if total > MAX_TEST_IMAGES_TOTAL_BYTES:
            errors.append(
                f"图片总量超过 {MAX_TEST_IMAGES_TOTAL_BYTES // 1048576}MB —— 已停止读取后面的图"
            )
            break
        if not content_type:
            #: 面板没给类型时按魔数猜**只用于选扩展名**；猜不出就拒（不做"尽力"）。
            content_type = _sniff_image_type(data)
        ext = TEST_IMAGE_TYPES.get(content_type)
        if not ext:
            errors.append(
                f"第 {index} 张：不支持的图片类型 {content_type or '(空)'}"
                f"（只认 jpeg / png / webp / gif）"
            )
            continue
        if not _looks_like_image(data, ext):
            errors.append(f"第 {index} 张：内容不像 {ext} 图片（魔数不符）—— 已拒绝")
            continue
        path = root / f"{_TEMP_PREFIX}{secrets.token_hex(6)}{ext}"
        try:
            path.write_bytes(data)
        except OSError as exc:
            errors.append(f"第 {index} 张：写临时文件失败（{type(exc).__name__}）")
            continue
        staged.append(path)
        attachments.append({
            "content_type": "image/jpeg" if ext == ".jpg" else f"image/{ext.lstrip('.')}",
            "url": str(path),
            "filename": filename or path.name,
            "size": len(data),
        })
    return attachments, errors, staged


def _sniff_image_type(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _looks_like_image(data: bytes, ext: str) -> bool:
    """魔数校验：防止"把任意文件改名成 .jpg"混进送审链路。"""
    magic = {
        ".jpg": (b"\xff\xd8\xff",),
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".webp": (b"RIFF",),
    }.get(ext, ())
    return any(data.startswith(m) for m in magic)


def _cleanup_uploads(paths: list["pathlib.Path"]) -> None:
    """删掉本次的临时文件。**失败不抛**（测试功能不许因为清理失败而报错）。"""
    for path in paths or ():
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("[N-Guard] 自检临时图片清理失败：%s", type(exc).__name__)

def build_probe_raw(
    text: str,
    *,
    group_ref: str = "",
    sender_name: str = "",
    attachments: Any = None,
) -> RawInbound | None:
    """把一条文本造成**未校验的原始入站字段**（``RawInbound``）。非法输入返回 ``None``。

    ⚠️ 必须是 ``RawInbound`` 而**不是** ``MessageEnvelope`` —— 这是真机踩出来的：
    ``GuardPipeline.handle(raw)`` 收的是"未经校验的原始字段"，它要自己走一遍
    零信任校验（``validate_inbound``）。传一个已校验形态进去，校验器会去找
    ``msg_elements`` 这类原始字段而找不到 —— 当时先在 ``platform_id`` 上失败，
    所以只表现为"接口通了但什么都没判"，非常容易误判成别的问题。

    刻意**不猜群**：不传 ``group_ref`` 时用一个明显的占位标识，
    这样面板上"未指定群 → 走全局默认策略"这件事是**看得见**的
    （而不是悄悄用了某个真实群的配置）。
    """
    token = str(text or "").strip()
    #: ★ 纯图允许空正文（2026-10-18）：旧版 `if not token: return None`
    #: 会把"只想测一张图"永远挡在门外。
    if (not token and not attachments) or len(token) > MAX_TEXT_CHARS:
        return None
    group = str(group_ref or "").strip()
    if group and (len(group) > MAX_GROUP_REF_CHARS or not group.isascii()):
        return None
    name = str(sender_name or "").strip()[:64] or "测试用户"
    # 各字段刻意保持"原始未清洗"的形态（role 用字符串、时间戳用当前时间）——
    # 让自检**走一遍真实的校验路径**，而不是绕过它。
    return RawInbound(
        platform="qq_official",
        platform_id=PROBE_PLATFORM_ID,
        group_ref=group or PROBE_GROUP_REF,
        sender_ref=PROBE_SENDER_REF,
        sender_name=name,
        message_id="SELFTEST",
        text=token,
        timestamp=time.time(),
        role="member",
        #: 图片走**原始字段**（与平台下发同形）⇒ 会经过真实的零信任校验与
        #: `parse_attachments`，而不是绕过它们直接塞 materials。
        attachments=list(attachments) if attachments else None,
    )


def _serialize(items: Any) -> list[dict[str, Any]]:
    """把 dataclass 元组转成可 JSON 化的列表。取不到一律空列表（面板不报错）。"""
    out: list[dict[str, Any]] = []
    for item in items or ():
        try:
            row = asdict(item)
        except TypeError:
            continue
        out.append({k: _plain(v) for k, v in row.items()})
    return out


def _plain(value: Any) -> Any:
    """把枚举 / 元组等转成 JSON 能表示的东西。"""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return str(getattr(value, "value", value))


def _split_dispatch(diagnostics: Any) -> tuple[str, str, str]:
    """从诊断串里取回分发结论 ``(plan, reason, handler)``。

    分发层把结论写成 ``dispatch:plan:…`` / ``dispatch:reason:…`` /
    ``dispatch:handler:…``（见 ``core.pipeline.GuardPipeline.handle``）——
    走 diagnostics 这条**既有**出口，不新增公共类型字段。取不到一律空串。
    """
    plan = reason = handler = ""
    for item in diagnostics or ():
        text = str(item)
        for prefix, setter in (
            ("dispatch:plan:", "plan"),
            ("dispatch:reason:", "reason"),
            ("dispatch:handler:", "handler"),
        ):
            if text.startswith(prefix):
                value = text[len(prefix):]
                if setter == "plan":
                    plan = value
                elif setter == "reason":
                    reason = value
                else:
                    handler = value
    return plan, reason, handler


async def run_selftest(
    services: Mapping[str, Any],
    text: str,
    *,
    group_ref: str = "",
    sender_name: str = "",
    mode: str = MODE_JUDGE,
    images: Any = None,
    image_urls: Any = None,
) -> dict[str, Any]:
    """对外入口：**先处理图片**（落临时文件），再走主体，最后必删临时文件。

    ``images``：``[{"filename":…, "content_type":…, "data_base64":…}]``（上传）；
    ``image_urls``：``["https://…"]``（粘贴地址）。两者可同时给。

    ⚠️ 上传的字节落进 `<data>/temp/nguard_selftest_*`，把**绝对路径**当
    `attachment.url` —— `infra.media_local.read_local` 本来就允许读那里
    （AstrBot 自己把图片改写成 `D:\\…\\media_image_*.jpg`），所以后面的
    取字节 / 哈希 / 归一化 / 视觉模型**全是生产那条路**，热路径零改动。
    """
    token_mode = str(mode or MODE_JUDGE).strip().lower() or MODE_JUDGE
    if token_mode not in MODES:
        return {"ok": False, "error": f"未知模式：{mode!r}（可选：{'/'.join(MODES)}）"}

    attachments, image_errors, staged = stage_uploads(services, images)
    try:
        for url in (image_urls or ()):
            token = str(url or "").strip()
            if not token:
                continue
            if not token.lower().startswith(("http://", "https://")):
                image_errors.append(f"只接受 http(s) 图片地址：{token[:40]}")
                continue
            attachments.append({
                "content_type": "image/jpeg",
                "url": token,
                "filename": (token.rsplit("/", 1)[-1][:80] or "remote-image"),
            })
        if not attachments and image_errors:
            #: 图片**一张都没落成** ⇒ 直接拒绝：否则用户会把「只测了文字」的结论
            #: 当成「图也测了」（超量 / 全被拒时尤其容易）。
            return {"ok": False, "error": "；".join(image_errors[:3])}
        result = await _run_selftest_body(
            services, text, group_ref=group_ref, sender_name=sender_name,
            mode=token_mode, attachments=attachments,
        )
        if attachments or image_errors:
            calls = result.get("llm_calls") or []
            sent = 0
            if calls and isinstance(calls[0], Mapping):
                sent = int(calls[0].get("image_count") or 0)
            notes = [
                str(d) for d in (result.get("diagnostics") or ())
                if str(d).startswith(("image:", "vision:"))
            ]
            result["images"] = {
                "attached": len(attachments),
                "sent": sent,
                "errors": list(image_errors),
                "notes": notes,
            }
        return result
    finally:
        #: ★ 临时文件**必删**（含异常路径）。
        _cleanup_uploads(staged)


async def _run_selftest_body(
    services: Mapping[str, Any],
    text: str,
    *,
    group_ref: str = "",
    sender_name: str = "",
    mode: str = MODE_JUDGE,
    attachments: Any = None,
) -> dict[str, Any]:
    """跑一次自检 / 模拟（**真实主体**；对外入口是 :func:`run_selftest`）。**永不抛异常**（面板接口不该因为一条测试消息而 500）。

    ``mode`` 缺省 ``"judge"`` ⇒ **返回体与前逐字段一致**（这是硬要求：
    前端「测试」页的既有字段不许动）。``"policy"`` ⇒ 额外带出
    ``mode`` / ``dispatch`` / ``planned_actions`` / ``skipped`` 四组字段。
    """
    token_mode = str(mode or MODE_JUDGE).strip().lower() or MODE_JUDGE
    if token_mode not in MODES:
        return {"ok": False, "error": f"未知模式：{mode!r}（可选：{'/'.join(MODES)}）"}
    is_policy = token_mode == MODE_POLICY

    raw = build_probe_raw(
        text, group_ref=group_ref, sender_name=sender_name, attachments=attachments
    )
    if raw is None:
        return {
            "ok": False,
            "error": (
                f"文本和图片至少要给一个 —— 文本为空或超长"
                f"（上限 {MAX_TEXT_CHARS} 字），或群标识不合法"
            ),
        }

    getter = services.get("pipeline")
    pipeline = getter() if callable(getter) else getter
    if pipeline is None:
        return {"ok": False, "error": "流水线尚未装配完成（插件可能还在启动）"}

    token = llm_trace.begin()
    try:
        outcome = await pipeline.handle(raw, selftest=not is_policy, simulate=is_policy)
    except Exception as exc:
        _log.warning("[N-Guard] 自检执行失败：%s", type(exc).__name__)
        return {"ok": False, "error": f"执行失败：{type(exc).__name__}"}
    finally:
        calls = llm_trace.end(token)

    decision = getattr(outcome, "decision", None)
    verdict: dict[str, Any] | None = None
    if decision is not None:
        verdict = {
            "violation": bool(getattr(decision, "violated", False)),
            "severity": int(getattr(decision, "severity", 0)),
            "category": str(getattr(decision, "category", "") or ""),
            "reason": str(getattr(decision, "reason", "") or ""),
        }

    # ⚠️ **必须区分"判过了"与"压根没判"** —— 这是本项目最忌讳的"假成功"：
    # 面板上显示"判为合规"，而实际上一次模型调用都没发生，用户会得出完全相反的结论。
    # 判据用留痕里的 provider_id：它是空的 ⇒ 没有可用的判定模型 ⇒ chat 直接返回 None。
    note = ""
    if not calls:
        note = "本次没有调用大模型（可能被关键词/正则/黑名单先行短路，或判定开关关闭）"
    elif not str(calls[0].get("provider_id") or ""):
        note = (
            "⚠️ **没有可用的判定模型**（judge_provider_id 为空）—— 本次**没有真的调用大模型**，"
            "所以下面这个结论不代表内容合规。"
            "请到「群与绑定 → 某个群 → 配置」里为它选一个判定模型，"
            "或在「设置 → 语义判定」里配好默认模型后重试。"
        )
    elif calls[-1].get("reply") is None:
        note = "模型调用没有返回内容（超时 / 失败 / 被中断）—— 请重试或检查模型配置。"

    diagnostics = list(getattr(outcome, "diagnostics", ()) or ())
    if is_policy:
        #: ⚠️ 必须留在响应里（面板会显示它）—— 见模块文档「两种模式」。
        note_text = (
            "模拟：**门照跑**（范围/豁免/未配置/命令/去重都参与），"
            "回答「这条消息从该群进来会走哪条路、放行后会被怎么处置」；"
            "处置、落记录、写缓存**一律不发生**（诊断里会看到 *:skipped:simulate）。"
        )
    else:
        #: judge 模式：**这半句话与旧版一字不差**（硬要求）。
        note_text = (
            "自检**绕过**范围门/豁免门/未配置门，强制走审核通道；"
            "不撤回、不禁言、不发通知、不落记录。"
            "它回答的是「这条内容会不会被判违规」，不是「这条消息会不会被处理」。"
        )

    result: dict[str, Any] = {
        "ok": True,
        # ⚠️ 这半句话必须留在响应里（面板会显示它）—— 见模块文档。
        "note": note_text,
        "input": {
            "text": raw.text,
            "group_ref": raw.group_ref,
            "sender_name": raw.sender_name,
        },
        "plan": str(getattr(outcome, "plan", "") or ""),
        "skip_reason": str(getattr(outcome, "skip_reason", "") or ""),
        "accepted": bool(getattr(outcome, "accepted", False)),
        "verdict": verdict,
        "rules": _serialize(getattr(outcome, "results", ())),
        "actions": _serialize(getattr(outcome, "action_results", ())),
        "diagnostics": diagnostics,
        "llm_calls": calls,
        "llm_note": note,
        #: 是否**真的判过**（调了模型且拿到了回复）。
        #: 面板据此把"没判"标成警告色 —— 否则"合规"两个字会骗人。
        "judged": bool(calls and str(calls[0].get("provider_id") or "") and calls[-1].get("reply")),
    }

    if is_policy:
        #: 模拟模式**新增**的四组字段（judge 模式一律不出现这些键 ⇒ 行为不变）。
        plan, reason, handler = _split_dispatch(diagnostics)
        actions = ()
        if decision is not None:
            actions = tuple(getattr(decision, "actions", ()) or ())
        result["mode"] = MODE_POLICY
        result["dispatch"] = {
            "plan": plan or result["plan"],
            "reason": reason or result["skip_reason"],
            "handler": handler,
        }
        #: 「判定出的动作集」—— 形状是**字符串列表**，与 diagnostics 一致。
        #: 取自决策产出（``Decision.actions``），**不是**执行结果：
        #: 模拟里根本没有执行，所以这份列表是"会发生什么"的**依据**。
        #: ⚠️ 它是**判定出的动作集**，不等于"实际会发生"：真实执行时还会
        #: 因处置阈值 / 生效范围/ 冷却防抖而被跳过 —— 例如 MUTE
        #: 可能返回 ``mute/skipped（未达到禁言阈值）``。面板若照字面展示成
        #: "会执行的动作"会**夸大**，所以另给一条口径说明给前端兜底。
        result["planned_actions"] = [str(getattr(a, "value", a)) for a in actions]
        result["planned_actions_note"] = (
            "这是**判定出的动作集**，实际执行时可能因阈值/生效范围被跳过"
        )
        #: 所有"被跳过/未执行"的诊断（含 act/record/raw_archive/缓存/preempt…）。
        result["skipped"] = [d for d in diagnostics if ":skipped:" in d]
    return result


async def _handle_selftest(services: Mapping[str, Any], kw: Mapping[str, Any]) -> Any:
    """POST 处理器：读请求 → 跑自检 → 包响应。**永不抛异常**。"""
    from features.webui_io import json_body, json_err, json_ok, merge_payload

    try:
        payload = merge_payload(await json_body(default={}), kw)
    except Exception as exc:
        return json_err(f"读取请求失败：{type(exc).__name__}")

    result = await run_selftest(
        services,
        str(payload.get("text") or ""),
        group_ref=str(payload.get("group_ref") or ""),
        sender_name=str(payload.get("sender_name") or ""),
        #: 缺省 ``judge``（行为与旧版一致）；前端「模拟」按 ``policy`` 传。
        mode=str(payload.get("mode") or MODE_JUDGE),
        #: 图片（2026-10-18）：上传走 base64 数组，粘贴地址走字符串数组。
        images=payload.get("images"),
        image_urls=payload.get("image_urls"),
    )
    if not result.get("ok"):
        return json_err(str(result.get("error") or "自检失败"))
    return json_ok(result)


async def _register_routes(services: Mapping[str, Any]) -> None:
    """注册自检路由。

    ⚠️ **必须在 on_startup 里注册，不能在 install 里** —— 这是真机踩出来的：
    ``install(ctx)`` 阶段拿到的 ``ctx.services`` 是装配器**拷过一份**的副本
    （``FeatureContext(services=dict(...))``），而主干注入的 ``pipeline`` / ``counters``
    是加在 ``assembled.services``（另一个 dict）上的 —— 两者不是同一个对象。
    在 install 里注册路由，handler 闭包捕获的是那份副本，运行期读 ``services["pipeline"]``
    永远是 ``None``，面板上表现为「流水线尚未装配完成（插件可能还在启动）」。

    ``on_startup`` 的钩子收到的是 ``assembled.services`` —— **同一个对象**，
    因此主干后加的键（在钩子循环之后注入）在运行期能被读到。
    """
    register = getattr(services.get("context"), "register_web_api", None)
    if not callable(register):
        # 没有框架上下文时（单测）不注册 —— 纯函数 run_selftest 仍可直接调用。
        return

    async def handler(**_kw: Any) -> Any:
        return await _handle_selftest(services, _kw)

    lifecycle = services.get("lifecycle")
    begin = getattr(lifecycle, "begin_external_request", None)
    end = getattr(lifecycle, "end_external_request", None)
    if callable(begin) and callable(end):
        async def tracked_handler(**kw: Any) -> Any:
            if not begin():
                return json_err("N-Guard 正在重载，请稍后重试。", 503)
            try:
                return await handler(**kw)
            finally:
                end()

        route_handler = tracked_handler
    else:
        route_handler = handler

    try:
        # ⚠️ 同一 route 的 GET 与 POST 必须分两次注册（框架约定，见 webui_feature）。
        # 这里只需要 POST。前缀与 webui_feature 的 ROUTE_PREFIX 一致 ——
        # 刻意写字面量而不是 import：两个功能之间不该有额外耦合。
        register(
            "/astrbot_plugin_n_guard/selftest",
            route_handler,
            ["POST"],
            "测试面板：跑一条消息的完整判定，并摊开送给模型的一切",
        )
    except Exception as exc:
        _log.warning("[N-Guard] 注册自检路由失败（已跳过）：%s", type(exc).__name__)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*SELFTEST_CONFIG_KEYS)
    ctx.on_startup("selftest_routes", _register_routes)


SELFTEST_FEATURE = FeatureSpec(
    name="selftest",
    install=install,
    description="测试面板后端：拿一条消息跑完整判定并摊开送审材料",
)


__all__ = [
    "MAX_TEXT_CHARS",
    "MODE_JUDGE",
    "MODE_POLICY",
    "MODES",
    "PROBE_GROUP_REF",
    "PROBE_PLATFORM_ID",
    "PROBE_SENDER_REF",
    "SELFTEST_FEATURE",
    "build_probe_raw",
    "run_selftest",
]
