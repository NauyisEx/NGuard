"""LLM 语义判定规则 —— 把一条消息交给模型，取回结构化结论。

拆分说明（2026-10-02）
---------------------
本文件原先 548 行，超出主干预算。按项目规矩**逻辑膨胀要拆分**，于是按
「三件不同的事」拆开：

| 模块 | 职责 |
| :--- | :--- |
| :mod:`core.rules.llm_spec` | 提示词**文案**的单一来源（用户默认规则 / 字段说明 / 输出格式 / 安全段） |
| :mod:`core.rules.llm_compose` | 提示词**拼装**与**选模型**（五段结构 / 带图时二选一用审图模型） |
| :mod:`core.rules.llm_prompt` | 待审内容的 nonce 定界模板（再导出文案常量） |
| :mod:`core.rules.llm_guard` | 注入防护（送审副本净化 + 注入特征识别） |
| :mod:`core.rules.llm_parse` | 输出解析（配平扫描 → JSON → 逐字段强制转换） |
| **本文件** | 规则本体：调模型、解析结论、异常兜底 |

三者**互不依赖**，因此本文件可以把它们的公开符号**再导出** ——
调用方（含测试）保持 `from core.rules.llm import ...` 不变，一行都不用改。

本规则的两条纪律
----------------
* **拿不到结论时返回「未判定」，绝不返回「合规」。** 模型超时 / 输出非法 /
  端口缺失，都必须让上层看得见并计数 —— 返回 PASS 等于给攻击者开了一条
  「把模型打挂就能绕过审核」的通道。
* **每一次调用都重新生成 nonce。** 定界符可预测就等于没有定界符。
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Mapping, Sequence

from .. import keys
from ..models import JudgeVerdict, MessageEnvelope, RuleContext, RuleResult
from .base import BaseRule, audit_text_of, empty_pass, undecided

# 再导出：调用方无需知道内部拆成了几个模块
from .llm_guard import (  # noqa: F401
    DEFAULT_INJECTION_WORDS,
    DEFAULT_SANITIZE_CHARS,
    injection_features,
    sanitize_for_judge,
)
from .llm_parse import (  # noqa: F401
    extract_json_obj,
    normalize_verdict,
    scan_balanced_obj,
)
from .llm_prompt import (  # noqa: F401
    CONTEXT_SUFFIX,
    DEFAULT_PREFIX,
    DEFAULT_SUFFIX,
    DEFAULT_SYSTEM_PROMPT,
    ESCALATION_SUFFIX,
    FIELD_GUIDE,
    OUTPUT_FORMAT,
    SECURITY_REMINDER,
    SECURITY_SUFFIX,
    build_judge_prompt,
)
from . import llm_trace

# 「提示词怎么拼 / 用哪个模型」的组装逻辑住在 llm_compose（本文件贴着行数预算）。
# 再导出 _system_prompt：既有测试从 core.rules.llm 取它，一行都不用改。
from .llm_compose import (  # noqa: F401
    _str_setting,
    _system_prompt,
    configured_chain,
    fallbacks_of,
    has_images,
    pick_provider,
)


class LlmRule(BaseRule):
    """调用大模型做语义判定。"""

    name = "llm"
    enabled_path = keys.LLM_ENABLE
    default_enabled = True
    default_severity = 7

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        # 送审对象是**合成后的文本**（正文 + 卡片 + 引用 + 语音转写）。
        subject = audit_text_of(envelope, ctx)
        if not subject or not subject.strip():
            return empty_pass(self.name)

        llm = _llm_from(ctx)
        if llm is None:
            # 未配置模型是**配置问题**，不是"这条消息没问题"。
            # 必须返回未判定，让流水线去计数与告警，否则会变成静默失效。
            return undecided(self.name, "未配置判定模型")

        settings = ctx.settings
        # 群配置管辖的字段（提示词 / 判定模型）走策略快照，其余仍看全局配置
        policy_view = getattr(ctx, "policy", None)
        history = _context_from(ctx)
        # 命中带「告知大模型」的词表 → 切换到「从严」提示词。
        # 注意：这只影响**判定严格度**，不改判定对象、不改处置逻辑。
        #
        # ★ v0.64.0 改：严格度开关**从"全局设置"搬到了词表自己身上** ——
        # 新模型下词表是实体，每份表自己勾「告知大模型」（`escalate_llm`），
        # 由匹配阶段写进 `materials["wl_hits"]`。原先这里读的两样东西都失效了：
        #   * `materials["sensitive_hits"]` —— 新阶段**不再产出**该键；
        #   * 全局键 `SENSITIVE_ESCALATE_LLM` —— 已列入待删的旧开关。
        # ⚠️ 若还按旧写法读，就是**静默失效**：用户勾了「告知大模型」却永远不从严。
        escalated = _escalated_by_wordlist(ctx)
        system_prompt = _system_prompt(
            settings,
            policy=policy_view,
            with_context=bool(history),
            escalated=escalated,
        )
        timeout = _timeout(settings)
        prefix = _str_setting(settings, keys.ADV_JUDGE_SECURITY_PREFIX, DEFAULT_PREFIX)
        suffix = _str_setting(settings, keys.ADV_JUDGE_SECURITY_SUFFIX, DEFAULT_SUFFIX)

        original = subject
        judge_text = sanitize_for_judge(original, ctx) or original
        suspect = injection_features(original, ctx)

        # 图片：归一化后的 data URI（或原始 URL）+ 缺失披露，都由 vision_prepare 阶段备好
        materials = getattr(ctx, "materials", None) or {}
        vision_images = tuple(materials.get("vision_images") or ())
        image_note = str(materials.get("image_disclosure") or "")
        # 本条消息是否**带图** —— 决定用主判定模型还是专用审图模型。
        # 判据同时看「真的送出去的图」与「图片槽位」：图下载失败时 vision_images 为空，
        # 但那条消息仍是图片消息，用审图模型更稳妥。
        image_present = has_images(materials, vision_images)

        prompt = build_judge_prompt(
            judge_text,
            nonce=secrets.token_hex(4),
            prefix=prefix,
            suffix=suffix,
            context=history,
            image_count=len(vision_images),
            image_note=image_note,
        )

        # 自检台留痕：**正常流量下是 no-op**（见 core/rules/llm_trace.py 的 contextvar 说明）。
        # 选模型只算一次 —— 以前这里与下面的 chat 各调一次 pick_provider，
        # 若两者判据不同就会出现"面板显示用 A 模型、实际用了 B"的错觉。
        chosen_provider = pick_provider(policy_view, has_images=image_present)
        # 降级候选链（有序）。端口自己不关心"有没有备用" ——
        # 装配了降级链时它会依次尝试，没装配时这个参数被安全忽略。
        # 见 core.rules.llm_compose.fallbacks_of 里"带图走专用审图模型时不降级"的理由。
        fallbacks = fallbacks_of(
            policy_view, primary=chosen_provider, has_images=image_present
        )
        llm_trace.note_call(
            system_prompt=system_prompt,
            prompt=prompt,
            provider_id=chosen_provider,
            image_count=len(vision_images),
        )

        # ⚠️ 优先用 ``chat_ex``：它会把**失败原因**一起交出来（超时 / 限流 /
        # 提示词被平台内容过滤 / 并发池忙）。只用 ``chat()`` 的话，
        # "模型坏了"与"提示词被平台拒了"在记录里长得一模一样 ——
        # 2026-10-06 那次「哪里都用不了」的排查就是因为丢掉原因而绕了远路。
        # 端口没实现 ``chat_ex`` 时退回 ``chat()``（老实现/替身），行为不变。
        #: ★ 判定留痕（2026-10-18）：记录**这一次调用**的原文 / 实际模型 / 耗时 / 解析结果。
        #: 开关关掉时 `_note_call` 直接返回 —— 不收集、不占内存、不落库。
        trace_on = _bool_setting(settings, keys.ADV_JUDGE_TRACE_ENABLE, True)
        call_ts = time.time()
        _t0 = time.monotonic()
        reason = ""
        used_provider = ""
        try:
            chat_ex = getattr(llm, "chat_ex", None)
            if callable(chat_ex):
                reply, reason, used_provider = await chat_ex(
                    system_prompt=system_prompt,
                    prompt=prompt,
                    timeout=timeout,
                    # 判定模型是**每群一份配置**：由策略层解析好，这里透传给端口。
                    provider_id=chosen_provider,
                    # 多张图**一起**送 —— 单张分开判会丢掉"图文合起来才违规"的情形
                    image_urls=vision_images,
                    # 中转站不稳定时按用户指定顺序换模型（见 infra/llm_chain.py）
                    fallbacks=fallbacks,
                )
            else:
                reply = await llm.chat(
                    system_prompt=system_prompt,
                    prompt=prompt,
                    timeout=timeout,
                    provider_id=chosen_provider,
                    image_urls=vision_images,
                    fallbacks=fallbacks,
                )
        except Exception:
            # 端口契约要求实现不抛异常，这里再兜一层。
            reply, reason, used_provider = None, "", ""

        # 记「收到了什么」与「实际是谁答的」—— 前者让面板判断"是模型答错了还是我们
        # 解析错了"，后者让面板显示**实际调通**的模型（降级生效时与首选不同：
        # 2026-10-15 真机，Deepseek 挂了、实际用降级 GLM，测试台却显示 Deepseek）。
        llm_trace.note_reply(reply)
        llm_trace.note_used(used_provider)

        #: 这次调用的**事实**（不含解析结果 —— 后面按分支补）。
        call: dict[str, Any] = {
            "call_ts": call_ts,
            "latency_ms": int((time.monotonic() - _t0) * 1000),
            "provider_id": chosen_provider,
            "used_provider_id": str(used_provider or ""),
            "reason": str(reason or ""),
            "reply": reply if isinstance(reply, str) else "",
            "ok": bool(isinstance(reply, str) and reply.strip()),
            "image_count": len(vision_images),
        }

        if not isinstance(reply, str) or not reply.strip():
            # 原因码如实带进"未判定"的理由里（面板/记录能看到是哪一类失败）。
            # 人话归因由 infra 层负责（日志/邮件/模型健康面板），
            # 领域层只传原因码 —— 它不认识"平台原话"那种传输细节。
            detail = "判定调用失败或超时"
            if reason and reason != "ok":
                detail = f"判定调用失败（{reason}）"
            _note_call(ctx, call, enabled=trace_on)
            return undecided(self.name, detail)

        verdict = normalize_verdict(
            extract_json_obj(reply),
            severity_min=_int_setting(settings, keys.ADV_JUDGE_SEVERITY_MIN, 0),
            severity_max=_int_setting(settings, keys.ADV_JUDGE_SEVERITY_MAX, 10),
            category_len=_int_setting(settings, keys.ADV_JUDGE_CATEGORY_LEN, 64),
            reason_len=_int_setting(settings, keys.ADV_JUDGE_REASON_LEN, 256),
            # 上下文编号的合法范围就是本次实际送进提示词的历史条数 ——
            # 两者必须同源，否则模型填的 #N 会与撤回目标错位。
            context_count=len(history),
        )
        if verdict is None:
            # 模型输出非法：只记录、不处置（由流水线统一处理 UNDECIDED）。
            call.update(parsed_ok=False)
            _note_call(ctx, call, enabled=trace_on)
            return undecided(self.name, "模型输出非法")

        #: 解析成功：先记**共同部分**，再按分支补「是不是违规」。
        #: ⚠️ 绝不能在这之前写死 `violation=True` —— 否则合规消息会被记成违规，
        #: 而"面板说违规、实际没处置"是最容易让人不信任那页数据的一种错。
        call.update(
            parsed_ok=True,
            violation=bool(verdict.violation),
            severity=int(verdict.severity),
            category=str(verdict.category or ""),
            judge_reason=str(verdict.reason or ""),
        )
        if verdict.violation:
            _note_call(ctx, call, enabled=trace_on)
            return RuleResult.violation(
                self.name,
                severity=verdict.severity,
                category=verdict.category or "语义判定",
                reason=verdict.reason,
                suspect=suspect,
                # 把"哪几条历史参与了违规"一路带到撤回目标阶段 ——
                # 连带撤回只撤这几条，而不是把送审的历史全撤。
                context_violations=verdict.context_violations,
            )

        #: ★ **合规也要留痕**（2026-10-18 用户报的核心缺口）：
        #: 旧版只有违规才进 `violations`，于是"为什么没处理"永远只能答到"模型判了不违规"，
        #: 而"模型到底回了什么"查不到。这里必须记，且与"没判"区分开。
        _note_call(ctx, call, enabled=trace_on)
        if suspect:
            # 模型判合规，但内容带注入特征 —— 标可疑、禁缓存。
            return RuleResult.suspect_hit(
                self.name,
                category="疑似提示词注入",
                reason="内容含提示词注入特征，已跳过缓存",
            )

        return empty_pass(self.name)


def _note_call(ctx: RuleContext, call: Mapping[str, Any], *, enabled: bool) -> None:
    """把**这一次调用**的留痕挂到 ``ctx.extra["llm_calls"]``。

    为什么挂在 extra 而不是返回值里：``RuleResult`` 是**判定结论**的公共类型，
    往里塞"原文 / 耗时 / 实际模型"会让所有消费者都得懂这些字段；
    而 `extra` 本来就是"本次运行的附加物"，且是**同一个 dict**（``JudgeStage`` 建好传进来的）。

    ⚠️ 只在开关打开时收集（关掉就一个字节都不留）；容量由**落库阶段**按
    ``judge_trace_max_calls`` 截断 —— core 不读那个键，避免又多一处配置来源。
    """
    if not enabled:
        return
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict):
        return
    bucket = extra.setdefault("llm_calls", [])
    if isinstance(bucket, list):
        bucket.append(dict(call))


def _escalated_by_wordlist(ctx: RuleContext) -> bool:
    """是否有命中的词表要求「**告知大模型**」（从严审核）。

    数据来源 = 匹配阶段写下的 ``materials["wl_hits"]``（形状见规格 §13.1）：
    每项带 ``escalate_llm``。**任一份命中表勾了它 ⇒ 本次从严**。

    ⚠️ 刻意**不**兼容旧键（``sensitive_hits`` / 全局 ``SENSITIVE_ESCALATE_LLM``）：
    留着旧路径就是"同一个效果两处开关"，而旧键在新阶段根本不再产出 ——
    那只会让"勾了却不生效"更难查。
    """
    materials = getattr(ctx, "materials", None)
    if not isinstance(materials, Mapping):
        return False
    hits = materials.get("wl_hits")
    if not isinstance(hits, (list, tuple)):
        return False
    for item in hits:
        if isinstance(item, Mapping) and item.get("escalate_llm"):
            return True
    return False


def _hits_from(ctx: RuleContext, name: str) -> tuple[str, ...]:
    """从采集材料里取命中词（敏感词 / 黑名单词）。取不到返回空元组。"""
    materials = getattr(ctx, "materials", None)
    if not isinstance(materials, Mapping):
        return ()
    raw = materials.get(name)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str) and item)


def _bool_setting(settings: Any, path: str, default: bool) -> bool:
    if settings is None:
        return default
    return settings.get_bool(path, default)


def _llm_from(ctx: RuleContext) -> Any:
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, Mapping):
        return None
    return extra.get("llm")


def _context_from(ctx: RuleContext) -> tuple[str, ...]:
    """从**采集材料**里取出「同一发送者的近期发言」。

    由 :class:`core.stages_builtin.ContextCollectStage` 采集、
    经 ``RuleContext.materials`` 传到这里。取不到时返回空元组
    （等同没有上下文），绝不抛异常。
    """
    materials = getattr(ctx, "materials", None)
    if not isinstance(materials, Mapping):
        return ()
    raw = materials.get("context")
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str) and item.strip())


def _int_setting(settings: Any, path: str, default: int) -> int:
    if settings is None:
        return default
    return settings.get_int(path, default)


def _timeout(settings: Any) -> float:
    if settings is None:
        return 12.0
    return settings.get_float(
        keys.ADV_JUDGE_TIMEOUT_SECONDS, 12.0, minimum=1.0)
