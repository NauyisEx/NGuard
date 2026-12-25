"""LLM 端口实现 —— 包住 AstrBot 的 provider。

这是**唯一**允许出现 ``astrbot`` 的地方之一（另一个是 ``adapters/``），
因此它刻意做得极薄：把两段文本发出去、把文本收回来，仅此而已。
提示词构造、注入防护、输出解析与校验全部在 ``core/rules/llm.py`` ——
换模型供应商时那些逻辑一行都不用动。

三条来自旧项目实战的硬约束
--------------------------
1. **绝不缓存 provider 对象**。AstrBot 在模型配置变更时会
   ``terminate`` 并重建 provider，缓存下来的对象会变成"改了模型没生效"，
   而且不报错。因此每次调用都现取。
2. **超时用 ``asyncio.wait_for`` 显式控制**，不依赖 SDK 自己的超时。
3. **任何失败返回 ``None``**，绝不抛异常 —— 上层会把 ``None`` 解释为
   "未判定"，而"未判定"只会被记录，不会导致误处置。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Sequence

from core.log import get_logger

from infra import llm_outage
from infra.llm_outage import backoff_ladder
#: 响应取值已按 400 行预算拆到 :mod:`infra.llm_text`（纯取值，零行为改动）。
#: 这里**再导出**：``infra.llm._extract_text`` 依然可用（私有名字，仅本文件使用）。
from infra.llm_text import _extract_text  # noqa: F401  (再导出)

_log = get_logger()

#: 重试前的等待。**模块级可替换**：测试把它 patch 掉就能秒级跑完
#: （``infra.llm._sleep = fake``），生产路径永远是 ``asyncio.sleep``。
_sleep: Callable[[float], Any] = asyncio.sleep

#: 预算用的时钟。**模块级可替换**：测试注入可控时钟，不必真的等几十秒。
#: 用单调时钟而不是 ``time.time()``：系统校时会让预算忽然多出一大截。
_monotonic: Callable[[], float] = time.monotonic

# 失败原因的分类与归因住在 :mod:`infra.llm_reasons`（本文件贴着 400 行预算）。
# 这里**再导出**：既有调用方 `from infra.llm import REASON_OK, FAILURE_REASONS`
# 一行都不用改 —— 模块拆了，引用点不该跟着动。
from infra.llm_reasons import (  # noqa: E402  (再导出)
    DETAIL_LOG_LIMIT,
    FAILURE_REASONS,
    REASON_BUSY,
    REASON_CONTENT_FILTER,
    REASON_EMPTY,
    REASON_ERROR,
    REASON_LABELS,
    REASON_NETWORK_DOWN,
    REASON_NEXT_STEPS,
    REASON_NOT_CONFIGURED,
    REASON_OK,
    REASON_RATE_LIMITED,
    REASON_TIMEOUT,
    TRIP_REASONS,
    clip_detail,
    describe_reason,
    is_content_filter,
    is_rate_limited,
    retry_after_of,
)


class AstrBotLlm:
    """AstrBot provider 的薄封装。实现 :class:`core.ports.LlmPort`。"""

    def __init__(
        self,
        context: Any,
        provider_id_getter: Callable[[], str],
        settings: Any = None,
    ) -> None:
        self._context = context
        self._provider_id_getter = provider_id_getter
        #: 配置门面（可为 ``None`` ⇒ 重试预算 / 闸门阈值一律取默认并留痕）。
        #:
        #: 传**对象本身**而不是抄成常量：面板改配置走的是同一个实例的
        #: ``replace_values``（见 ``features.services_feature._load_plugin_settings``），
        #: 所以这里每次读都拿到最新值 —— "面板改了要重启"是这个项目反复踩的坑。
        self._settings = settings
        # 闸门/预算的阈值是配置项，而"消息边界"由 chain 掌握 —— 把它俩接起来：
        # 绑的是**取值回调**而不是快照，面板改完立即生效（见 _load_plugin_settings）。
        llm_outage.bind_settings(lambda: self._settings)
        #: 最近一次调用失败时**平台的原话**（已截断）与它给的 ``Retry-After``。
        #:
        #: 为什么要留在这里而不是随返回值传出去：``chat_ex`` 的契约是
        #: ``(文本, 原因码)``，改签名会牵动所有实现与调用方。而"平台原话"是
        #: **诊断信息**，调用方按需 ``getattr`` 取即可（取不到就是没有）。
        #: 这也是本次修复的核心诉求：**不许再把平台原话丢掉**。
        self._last_detail = ""
        self._last_retry_after: float | None = None
        #: 最近一次失败的**类别**（``network`` / ``timeout`` / ``provider`` / 空串）。
        #:
        #: 它和 ``reason`` 是两件事：``reason`` 告诉上层"该怎么处置"（换候选 / 不重试），
        #: 类别告诉本层"**要不要在同一候选上再等一等**"。断网与上游慢都会报
        #: ``timeout``/``error``，但只有"网络级失败"才该喂给断网闸门。
        self._last_failure_class = ""

    def bind(self, context: Any) -> None:
        self._context = context

    @property
    def last_detail(self) -> str:
        """最近一次失败的平台原话（截断约 200 字）；没有则空串。"""
        return self._last_detail

    @property
    def last_retry_after(self) -> float | None:
        """最近一次限流里平台给的 ``Retry-After``（秒）；没有则 None。"""
        return self._last_retry_after

    @property
    def last_failure_class(self) -> str:
        """最近一次失败的类别：``network`` / ``timeout`` / ``provider`` / 空串。

        上层（面板 / 诊断）据此区分"本机网络断了"与"上游慢/上游报错"，
        但**处置仍然看原因码** —— 类别只用来决定"要不要在同一候选上再等一等"。
        """
        return self._last_failure_class

    async def chat(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> str | None:
        """单轮对话，**只返回文本**（失败返回 ``None``）。签名保持不变。

        ⚠️ ``fallbacks`` 在这里**被忽略** —— 本类是"一个模型"的实现，
        降级链是 :class:`infra.llm_chain.ChainLlm` 的职责（由它包住本类）。
        两个类都接受这个参数，是为了让判定层**不必知道**自己被谁包着：
        未装配降级链时多传的参数被安全忽略，行为与改造前**完全一致**。

        需要知道"为什么没拿到回复"的调用方请用 :meth:`chat_ex`。
        """
        text, _reason = await self.chat_ex(
            system_prompt=system_prompt,
            prompt=prompt,
            timeout=timeout,
            provider_id=provider_id,
            image_urls=image_urls,
            fallbacks=fallbacks,
        )
        return text or None

    async def chat_ex(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> tuple[str, str]:
        """同 :meth:`chat`，但返回 ``(文本, 原因)``。原因见 :data:`REASON_OK` 一族。

        **绝不抛异常**；失败时文本为空串、原因说明为什么。
        """
        # 优先用调用方传来的（= 策略快照里的**群配置**），
        # 只有它没给才回落到插件级默认 —— 与"每群一份配置"的边界一致。
        chosen = str(provider_id or "").strip()
        if not chosen:
            try:
                chosen = str(self._provider_id_getter() or "").strip()
            except Exception:
                chosen = ""

        if not chosen:
            return "", REASON_NOT_CONFIGURED

        provider = self._resolve(chosen)
        if provider is None:
            # 配了 id 但框架里取不到 —— 与"没配"成因不同，但都不能调。
            return "", REASON_NOT_CONFIGURED

        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
        }
        images = [url for url in (image_urls or ()) if isinstance(url, str) and url]
        if images:
            kwargs["image_urls"] = images

        settings = self._settings

        # -- 断网闸门（**按消息**判断，不是按候选）---------------------------
        # 门开着（连续多次网络级失败）且本条消息不放探针 ⇒ **一次模型调用都不发**。
        # ⚠️ 结论由 chain 在消息开始时快照一次（``message_blocked``）：首选自己连不上
        # 不能把**同一条消息**的备用候选拦在门外 —— 2026-10-17 独立验证抓到的阻断级回归
        # （首选 ConnectionRefused、备用健康，结果备用一次都没被调用）。
        # 为什么放在"取到 provider"之后：没配模型是**配置错误**，必须优先暴露；
        # 若被"网络不可用"盖住，用户会去查网络，而真正要改的是模型绑定。
        if llm_outage.message_blocked(settings):
            self._last_detail = "断网闸门打开中：本机网络不可用，已跳过本次调用"
            self._last_retry_after = None
            self._last_failure_class = "network"
            snap = llm_outage.snapshot()
            _log.info(
                "[N-Guard] 断网闸门打开中，跳过本次判定（剩余冷却 %.1fs / 连续失败 %d 次 / "
                "冷却 %.1fs）。网络恢复后会自动继续。",
                float(snap.get("cooldown_remaining", 0.0)),
                int(snap.get("failures", 0)),
                float(snap.get("cooldown_seconds", 0.0)),
            )
            return "", REASON_NETWORK_DOWN

        # -- 失败重试：三次改动，理由都留在这里（**不是删旧注释**）----------
        #
        # ① 2026-10-03 真机实测：首次调用经常**拿不到内容** —— 第一次耗 8 秒返回空、
        #    紧接着第二次 0.6 秒就成功。典型成因是首次要建连接（DNS / TLS / 上游冷启动）。
        #    于是有了"失败重试一次"。
        #
        # ② 2026-10-06 **把超时排除在重试之外**，当时的理由是：
        #    * 上面那条实测针对的是"**返回空**"，不是"超时"；
        #    * 判定层有降级链（v0.44.0），在本模型上多等一轮 = 整条链多花一个
        #      ``timeout``；而链的总耗时被当作"违规消息还来不来得及撤回"的约束
        #      （按**平台窗口 2 分钟**算）：6 个候选 × (12s × 2) = 144 秒 > 窗口，
        #      改成超时不重试 = 6 × 12 = 72 秒。
        #
        # ③ 2026-10-17 **改回来（超时 / 断网都重试）**，三条理由：
        #    * **"2 分钟窗口"这个前提经实测不成立**。平台文档只能参考（用户原话：
        #      「不要相信 QQ 开放平台的文档」）：``N_GUARD_FACTS.md:63`` 记着实测
        #      **150 秒、5702 秒**的消息都撤回成功了；用户的口径是「撤回请求发出去，
        #      撤不撤得了是开放平台的事」。⇒ **不许**再用窗口给重试预算设上限，
        #      只留纯工程上限（下面两个参数，**都可配**）。
        #    * 用户机器**会断网几秒到数十秒再自动连上**。这段时间里"换下一个候选"
        #      毫无意义：6 个候选会在**同一个**断网窗口里挨个超时，等于把一次断网
        #      放大成 6 次等待。正确做法是**在同一个候选上等一等再试**。
        #    * 超时的请求**永不返回**（用户实测），所以重试不是浪费：网络第 3 秒
        #      回来，第 2 次尝试就能成功；不重试则这条消息直接"未判定"。
        #
        # 现行策略（时间预算**按消息共享** + 可配退避阶梯）：
        #   * ``timeout`` ⇒ **同一候选**按阶梯重试，直到成功或本条消息的
        #     ``judge_network_deadline_seconds`` 用完（跨候选共享，见 message_elapsed）。
        #     丢包需要"等一等再试同一端点"，这才是阶梯的用武之地。
        #   * ``network``（**即时型**连接失败：拒绝 / DNS / 不可达）⇒ **不重试同一候选，
        #     立刻交给链换下一个**。2026-10-17 独立验证的修正：拒绝是**确定性**的，
        #     重试同一端点纯浪费（实测首选会重试 10 次、55 秒，且把闸门顶开把备用拦死）；
        #     而"本机断网"靠 N 个候选各失败一次（约 0.2 秒）就足够判定了。
        #   * ``rate_limited`` / ``content_filter`` ⇒ **立刻 break**（换下一个候选）：
        #     重试只会加重超限 / 同一段提示词会被同样拒掉（平台原话"重试无用"）。
        #   * 其它（``provider``：异常 / 空回复）⇒ 保留原有的"**重试一次**"。
        last_reason = REASON_EMPTY
        ladder = backoff_ladder(settings)
        deadline = llm_outage.network_deadline_seconds(settings)
        network_retries = 0
        provider_retries = 0
        while True:
            text, reason = await self._once_ex(provider, kwargs, timeout)
            if text:
                # 拿到文本 = 网络是通的：闸门清零（探针成功也走这里）。
                llm_outage.note_success()
                # 记"本候选成功"（空串）：整链里只要有成功，finish_message 就不喂闸门。
                llm_outage.note_attempt("", settings)
                return text, REASON_OK
            last_reason = reason
            failure_class = self._last_failure_class
            if reason in (REASON_RATE_LIMITED, REASON_CONTENT_FILTER):
                break
            if failure_class == "timeout":
                # 丢包 ⇒ 同一点等一等再试；预算**跨候选共享**（message_elapsed），
                # 所以后面的候选不会各自再拿一份完整预算。
                delay = ladder[min(network_retries, len(ladder) - 1)]
                if llm_outage.message_elapsed() + delay >= deadline:
                    break
                await _sleep(delay)
                network_retries += 1
                continue
            if failure_class == "network":
                # 即时型连接失败：确定性，重试同一端点无意义 ⇒ 交给链换下一个。
                break
            # 其它失败（异常 / 空回复）：沿用旧行为，只再试一次。
            if provider_retries >= 1:
                break
            provider_retries += 1
            _log.info(
                "[N-Guard] 语义判定首次调用没拿到内容，重试一次"
                "（常见于首次建连接的抖动）"
            )
        # 把本候选的结局交给闸门（**按消息**结算：整链都网络类才记一次）。
        llm_outage.note_attempt(self._last_failure_class, settings)
        return "", last_reason

    async def chat_once_ex(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> tuple[str, str]:
        """只调用一次，不经过断网重试或降级链（中转站兜底专用）。

        它仍复用 AstrBot provider 的解析与异常分类，但把"是否继续尝试"
        完整交给调用它的中转站调度器，避免一次兜底再放大成多轮请求。
        """
        del fallbacks
        chosen = str(provider_id or self._provider_id_getter() or "").strip()
        if not chosen:
            return "", REASON_NOT_CONFIGURED
        provider = self._resolve(chosen)
        if provider is None:
            return "", REASON_NOT_CONFIGURED
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
        }
        images = [url for url in (image_urls or ()) if isinstance(url, str) and url]
        if images:
            kwargs["image_urls"] = images
        return await self._once_ex(provider, kwargs, timeout)

    async def _once_ex(
        self, provider: Any, kwargs: dict[str, Any], timeout: float
    ) -> tuple[str, str]:
        """单次调用，返回 ``(文本, 原因)``；**不抛异常**。

        已对照 AstrBot 源码核实（commit 9d4f523）：
        ``provider.text_chat`` 原生支持 ``image_urls`` 与 ``system_prompt``；
        ``context.get_provider_by_id`` 是**同步**方法（取不到自己记 warning 返回 None）。
        """
        try:
            call = provider.text_chat(**kwargs)
            if asyncio.iscoroutine(call) or isinstance(call, asyncio.Future):
                response = await asyncio.wait_for(call, timeout=max(1.0, float(timeout)))
            else:
                response = call
        except asyncio.TimeoutError:
            self._last_detail = f"超时（{float(timeout):.1f}s 内没有返回）"
            self._last_retry_after = None
            self._last_failure_class = "timeout"
            _log.warning("[N-Guard] 语义判定超时（%.1fs）", float(timeout))
            return "", REASON_TIMEOUT
        except Exception as exc:
            # ⚠️ **必须记平台原话**。旧代码只记 `type(exc).__name__`，
            # 于是"提示词被平台内容过滤拒绝（code 1301）"与"网络断了"在日志里
            # 长得一模一样 —— 本次排查多绕一大圈的直接原因就在这里。
            detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self._last_detail = clip_detail(detail)
            self._last_retry_after = None
            if is_rate_limited(detail):
                self._last_retry_after = retry_after_of(detail)
                self._last_failure_class = "provider"
                _log.warning(
                    "[N-Guard] 语义判定被**限流**（并发/频率超限）—— 本次不重试，"
                    "换下一个候选并对该额度组冷却退避。平台原话：%s",
                    self._last_detail,
                )
                return "", REASON_RATE_LIMITED
            if is_content_filter(detail):
                self._last_failure_class = "provider"
                _log.warning(
                    "[N-Guard] 判定提示词被平台**内容过滤**拒绝（code 1301）——"
                    "**重试无用**：请修改判定提示词或换模型。"
                    "注意这是「提示词被拒」，不是「模型不健康」。平台原话：%s",
                    self._last_detail,
                )
                return "", REASON_CONTENT_FILTER
            if llm_outage.is_network_exception(exc):
                # 判据见 ``infra.llm_retry_policy.is_network_exception``：只认连接类
                # 异常类型与底层固定措辞（DNS / 连接重置 / 不可达），**不认 HTTP 码**。
                self._last_failure_class = "network"
                _log.warning(
                    "[N-Guard] 语义判定**连接阶段失败**（多半是本机断网 / DNS / 代理）："
                    "%s。平台原话：%s —— 立即换下一个候选（拒绝/不可达重试同一端点无意义）。",
                    type(exc).__name__,
                    self._last_detail,
                )
                # ⚠️ 返回 ``network_down`` 而不是 ``error``（2026-10-17 独立验证的修正）：
                # ``error`` 在 :data:`TRIP_REASONS` 里 ⇒ 链会把这**记成模型的失败**，
                # 实测 3 条断网消息就把候选停用 300 秒并连发 3 封"模型已暂停使用"；
                # 更糟的是候选全 disabled 后探针认领了却一次 attempt 都发不出去
                # ⇒ 闸门永久锁死（只能重启）。而 ``network_down`` **不计入熔断**。
                return "", REASON_NETWORK_DOWN
            self._last_failure_class = "provider"
            _log.warning(
                "[N-Guard] 语义判定调用失败：%s。平台原话：%s",
                type(exc).__name__,
                self._last_detail,
            )
            return "", REASON_ERROR
        text = _extract_text(response)
        if text:
            # ⚠️ **不清空** ``_last_failure_class``：它的语义是"最近一次**失败**的类别"。
            # 成功一次就把成因抹掉，反而让面板/诊断看不出"刚才那串失败是断网还是上游慢"。
            return str(text), REASON_OK
        self._last_failure_class = "provider"
        return "", REASON_EMPTY

    def _resolve(self, provider_id: str) -> Any:
        """每次现取 provider。

        **刻意不缓存** —— provider 会在配置变更时被框架重建，
        缓存对象会导致"改了模型但仍在用旧模型"，且不会有任何报错。
        """
        getter = getattr(self._context, "get_provider_by_id", None)
        if not callable(getter):
            return None
        try:
            return getter(provider_id)
        except Exception as exc:
            _log.warning("[N-Guard] 取判定模型失败：%s", type(exc).__name__)
            return None
