"""群资料功能 —— 把 QQ 开放平台能给的群信息取回、落库，供面板显示。

用户的话
--------
> 「QQ开放平台是能够获取到群聊名称的，这个也要显示在控制台当中。
>   绑定之后，把QQ开放平台能获取到的消息都显示出来。」

平台能给什么（一手文档，见 docs/PLATFORM-CAPABILITY.md）
------------------------------------------------------
* ``GET /v2/groups/{openid}/info``       → 群名称 / 人数 / 简介 / 分类 / 标签
* ``GET /v2/groups/{openid}/bot_state``  → 机器人接收设置 / 群内角色

**11253 = 接口仅白名单机器人可用。** 这不是故障，是"还没开通" ——
必须如实降级成 ``not_enabled`` 并在面板上写清楚，**绝不当故障报**（本项目硬纪律）。

屏幕上的三句话
--------------
面板只需要三样东西，因此本服务只翻译三样：
``code``（机器可读结果码）/ ``hint``（人话：为什么没取到或一切正常）/
``recv_hint``（接收设置的人话）。接收设置那句尤其有用 ——
它直接解释了"为什么机器人收不到某些消息"。

与上游并行开发的边界
--------------------
端口方法 ``PlatformPort.group_profile`` 与数据结构 ``GroupProfile`` 由平台适配
并行提供。本模块**只按冻结接口消费**：返回值一律用 ``getattr`` 逐字段读取，
``CODE_NOT_ENABLED`` 也做守卫导入。这样即使上游尚未合入，本模块仍能导入、
装配，并优雅降级为「借不到客户端」—— 而不是一个功能缺依赖就把整个插件拖垮。
"""

from __future__ import annotations

import time
from typing import Any, Mapping

from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from features.groupmeta_cache import RefreshGuard

_log = get_logger()

try:  # 上游 core.models 提供该常量；守卫导入保证极端情况下（上游回退/未合入）仍可导入
    from core.models import CODE_NOT_ENABLED
except ImportError:  # pragma: no cover - 正常路径走上面分支
    CODE_NOT_ENABLED = "not_enabled"

#: 本模块用到的结果码（与平台端口约定一致）。
CODE_OK = "ok"
CODE_NO_CLIENT = "no_client"
CODE_FAILED = "failed"
#: 本插件自己限流的结果码（与平台的 429 区分开：这是**我们**限的）。
CODE_RATE_LIMITED = "rate_limited"

#: 群资料拉取受平台端口的超时约束；该超时由 ``advanced.api_timeout_seconds`` 配置，
#: 端口在装配时读到它，因此本功能声明消费该键（面板改这里即影响取数等待时长）。
GROUPMETA_CONFIG_KEYS: tuple[str, ...] = (keys.ADV_API_TIMEOUT_SECONDS,)

#: 借不到客户端时的可读说明（如实降级，不是故障）。
_NO_CLIENT_DETAIL = "机器人还没收到过消息，暂时借不到平台客户端。先在群里发一条消息再试。"

#: 结果码 → 人话。**这些文案是给用户看的。**
_CODE_HINTS: dict[str, str] = {
    CODE_OK: "",
    CODE_NOT_ENABLED: (
        "平台未开通「群信息」接口（错误码 11253，仅白名单机器人可用）。"
        "这不是故障 —— 拿不到群名不影响审核与通知。"
    ),
    CODE_NO_CLIENT: (
        "机器人还没收到过消息，暂时借不到平台客户端。先在群里发一条消息，再点一次。"
    ),
    # 平台客户端不支持该接口 —— 同样是"拿不到"，不是故障
    "not_supported": (
        "当前平台客户端不支持该接口（botpy 不可用或接口不可用）。"
        "这不是故障 —— 拿不到群名不影响审核与通知。"
    ),
    "timeout": "平台调用超时，稍后重试",
    # 这条要能区分"是我们自己限的" —— 否则用户以为是平台在限他，会去等而不是
    # 意识到插件有个 15 次/分钟的上界。必须保留"限频"二字（有测试守着）。
    CODE_RATE_LIMITED: "本插件自己限制的：平台限频 30 次/分钟，请稍后再试",
}

#: 接收设置 → 人话。**这条极其有用**：它解释了"为什么机器人收不到某些消息"。
_RECV_HINTS: dict[str, str] = {
    "all": "接收群内全部消息",
    "only_mention": "只接收 @机器人 的消息 —— 直接发内容不会被收到",
    "mention_and_context": "接收 @机器人 的消息及其上下文",
}

#: 群内角色 → 人话。
_ROLE_LABELS: dict[str, str] = {
    "owner": "群主",
    "admin": "管理员",
    "member": "普通成员",
}

#: 本插件自己限流时给用户看的原因（与平台 429 区分开）。
#: 缓存与节流的具体策略（TTL / 滑动窗口 / 上界推导）在 :mod:`features.groupmeta_cache`。
_RATE_LIMITED_DETAIL = "本插件自己限制的：平台限频 30 次/分钟，请稍后再试"


def describe_recv(setting: str) -> str:
    """接收设置的人话。空值保持空；未知取值原样返回（不假装认识）。"""
    text = str(setting or "")
    if not text:
        return ""
    return _RECV_HINTS.get(text, text)


def member_role_label(role: str) -> str:
    """群内角色的人话；未知角色返回空串。"""
    return _ROLE_LABELS.get(str(role or ""), "")


class GroupMetaService:
    """群资料服务：``refresh`` 取数落库，``snapshot`` 供面板读，``describe`` 出人话。"""

    def __init__(
        self,
        *,
        store: Any = None,
        platforms: Any = None,
        settings: Any = None,
        clock: Any = None,
    ) -> None:
        self._store = store
        self._platforms = platforms
        self._settings = settings
        self._clock = clock
        # 缓存 + 全局节流（每群 TTL / 跨群 15 次每分钟）。只看注入的 clock 计时，
        # 因此测试能喂假时钟推进时间，不需要 sleep。
        self._guard = RefreshGuard()

    # -- 内部工具 ---------------------------------------------------------

    def _now(self) -> float:
        getter = getattr(self._clock, "now", None)
        if callable(getter):
            try:
                return float(getter())
            except Exception:
                # 时钟坏了不该让取数失败，退回系统时间并留痕
                _log.warning("[N-Guard] 时钟服务取值失败，群资料改用系统时间")
                return time.time()
        return time.time()

    def _client(self) -> Any:
        """借最近一次事件见到过的平台客户端；借不到返回 ``None``。"""
        platforms = self._platforms
        latest = getattr(platforms, "latest", None) if platforms is not None else None
        if not callable(latest):
            return None
        try:
            return latest()
        except Exception as exc:
            _log.warning("[N-Guard] 取平台客户端失败（按「借不到」处理）：%s", exc)
            return None

    async def _persist(self, record: Mapping[str, Any]) -> int:
        """落库，返回写入条数。**不做假成功**：没写进去就返回 0，由上层如实反映。"""
        saver = getattr(self._store, "save_group_meta", None)
        if not callable(saver):
            return 0
        try:
            return int(await saver([record]))
        except Exception as exc:
            _log.warning("[N-Guard] 群资料落库失败：%s", exc)
            return 0

    # -- 面板读 -----------------------------------------------------------

    async def snapshot(self) -> dict[str, dict[str, Any]]:
        """面板读：``{group_ref: 记录}``。库为空或不可用时返回 ``{}``（面板显示「未知」）。"""
        loader = getattr(self._store, "load_group_meta", None)
        if not callable(loader):
            return {}
        try:
            data = await loader()
        except Exception as exc:
            _log.warning("[N-Guard] 读取群资料快照失败（面板显示「未知」）：%s", exc)
            return {}
        return dict(data) if isinstance(data, Mapping) else {}

    def describe(self, record: Mapping[str, Any] | None) -> dict[str, str]:
        """把记录翻译成面板要的三样：``code`` / ``hint`` / ``recv_hint``。"""
        data = record if isinstance(record, Mapping) else {}
        code = str(data.get("code") or "")
        recv_hint = describe_recv(str(data.get("recv_msg_setting") or ""))
        if code in ("", "never"):
            return {
                "code": "",
                "hint": "还没取过群信息（点「取群信息」）",
                "recv_hint": recv_hint,
            }
        return {
            "code": code,
            "hint": _CODE_HINTS.get(code, "取群信息失败（%s）" % code),
            "recv_hint": recv_hint,
        }

    # -- 取数 -------------------------------------------------------------

    async def refresh(self, group_ref: str) -> dict[str, Any]:
        """去平台取一次群资料 → 落库 → 返回该群记录（含 ``code`` / ``detail``）。

        **如实降级而非报故障**：拿不到群名不影响审核与通知，所以
        "借不到客户端"与"平台未开通"都返回可读原因，而不是抛异常。
        """
        ref = str(group_ref or "").strip()
        if not ref:
            return self._plain(CODE_FAILED, "", "群标识为空")

        port = self._client()
        if port is None:
            # 没有端口 = 机器人还没收到过消息 —— 这是如实降级，不是故障
            return self._plain(CODE_NO_CLIENT, ref, _NO_CLIENT_DETAIL)
        getter = getattr(port, "group_profile", None)
        if not callable(getter):
            # 旧端口没有这个方法：同样归入"借不到"，并说清楚该怎么办
            return self._plain(
                CODE_NO_CLIENT,
                ref,
                "当前平台客户端不支持群资料接口（端口版本过旧），请更新插件后重试。",
            )

        # 到这里才会**真正发 HTTP**。缓存与节流都只作用于这一段 ——
        # 前面的"借不到客户端 / 端口过旧"不打平台，不该被缓存或计额度：
        # 否则用户"发条消息再点一次"会拿到 60 秒前的陈旧 no_client。
        now = self._now()
        cached = self._guard.lookup(ref, now)
        if cached is not None:
            return cached
        if not self._guard.allow(now):
            # 如实返回，不静默丢弃、也不抛异常：面板能显示"是我们自己限的"
            return {
                **self._plain(CODE_RATE_LIMITED, ref, _RATE_LIMITED_DETAIL),
                "cached": False,
                "age_seconds": 0,
            }

        self._guard.mark_call(now)
        try:
            profile = await getter(ref)
        except Exception as exc:
            # 端口约定不抛异常；真的抛了也不能让面板点一下就崩，记下并如实返回
            record = self._plain(
                CODE_FAILED, ref, "调用平台失败（%s）" % type(exc).__name__
            )
            await self._persist(record)
            self._guard.store(ref, now, record)
            return {**record, "cached": False, "age_seconds": 0}

        if profile is None:
            record = self._plain(CODE_FAILED, ref, "平台没有返回群资料")
            await self._persist(record)
            self._guard.store(ref, now, record)
            return {**record, "cached": False, "age_seconds": 0}

        record = self._record_from_profile(ref, profile)
        written = await self._persist(record)
        if not written and str(record.get("code") or "") == CODE_OK:
            # 禁止假成功：平台取到了但没落盘，就不能对外宣称 ok
            record = {
                **record,
                "code": CODE_FAILED,
                "detail": "群资料已取到，但落库失败（存储未就绪或写入失败）；本次结果不会保留。",
            }
        self._guard.store(ref, now, record)
        return {**record, "cached": False, "age_seconds": 0}

    def _plain(self, code: str, ref: str, detail: str) -> dict[str, Any]:
        return {
            "group_ref": ref,
            "code": code,
            "detail": detail,
            "updated_at": self._now(),
        }

    def _record_from_profile(self, ref: str, profile: Any) -> dict[str, Any]:
        """端口返回的 ``GroupProfile``（鸭子类型）→ 落库记录。

        逐字段 ``getattr``：上游字段名微调时这里不会崩，缺字段取默认值。
        """
        now = self._now()
        fetched = _safe_float(getattr(profile, "fetched_at", 0.0), 0.0)
        return {
            "group_ref": ref,
            "name": _safe_str(getattr(profile, "name", "")),
            "member_num": _safe_int(getattr(profile, "member_num", 0), 0),
            "finger_memo": _safe_str(getattr(profile, "finger_memo", "")),
            "class_text": _safe_str(getattr(profile, "class_text", "")),
            "tags": _safe_tags(getattr(profile, "tags", ())),
            "recv_msg_setting": _safe_str(getattr(profile, "recv_msg_setting", "")),
            "member_role": _safe_str(getattr(profile, "member_role", "")),
            # 上游字段名是 allow_proactive_msg；同时容忍旧名 allow_proactive
            "allow_proactive": bool(
                _first(profile, ("allow_proactive_msg", "allow_proactive"), False)
            ),
            "joined_at": _safe_str(getattr(profile, "joined_at", "")),
            "code": _safe_str(getattr(profile, "code", "")) or CODE_FAILED,
            "detail": _safe_str(getattr(profile, "detail", "")),
            "updated_at": fetched if fetched > 0 else now,
        }


def _first(source: Any, names: tuple[str, ...], default: Any) -> Any:
    """按候选字段名取值，取到第一个非 ``None`` 的即返回。"""
    for name in names:
        value = getattr(source, name, None)
        if value is not None:
            return value
    return default


def _safe_str(value: Any) -> str:
    return "" if value is None else str(value)


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("group_meta", _build_group_meta)


def _build_group_meta(services: Mapping[str, Any]) -> GroupMetaService:
    return GroupMetaService(
        store=services.get("store"),
        platforms=services.get("platforms"),
        settings=services.get("settings"),
        clock=services.get("clock"),
    )


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*GROUPMETA_CONFIG_KEYS)


GROUPMETA_FEATURE = FeatureSpec(
    name="groupmeta",
    provide=provide,
    install=install,
    description="群资料：从 QQ 开放平台取群名称/人数/接收设置并落库，未开通时如实降级",
)


__all__ = [
    "CODE_FAILED",
    "CODE_NO_CLIENT",
    "CODE_OK",
    "CODE_RATE_LIMITED",
    "GROUPMETA_CONFIG_KEYS",
    "GROUPMETA_FEATURE",
    "GroupMetaService",
    "describe_recv",
    "install",
    "member_role_label",
    "provide",
]
