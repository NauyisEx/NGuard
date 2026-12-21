"""面板的**群资料写操作** —— 点一下「取群信息」就把群名/人数/接收设置抓回来。

从 ``features/webui_actions.py`` 拆出（那支贴着 400 行预算）。
本模块只管一件事：把一个绑定记录解析成群，去平台取一次资料，如实回给面板。

群信息本身**不含机密**（就是群名、人数、机器人接收设置、机器人在群内的角色），
所以可以原样回给前端。但有一条纪律必须守住：

**"取不到"不是 HTTP 错误。**
平台没开通 / 借不到客户端 / 群还没绑定，都是**业务结果** ——
接口应当 200 + 完整字段，让前端显示"为什么没取到"。
只有 ``record_id`` 本身有问题（给的空、库里找不到、记录没有 ``group_ref``）
才用 400 —— 那说明调用方给错了东西。把业务结果做成 4xx/5xx
会让人以为接口坏了，于是一个"平台还没开通"的正常状态看起来像故障。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from features.cache_feature import drop_dedup_cache
from features.groupmeta_feature import member_role_label
from features.settings_feedback import describe_failures
from features.webui_io import json_body, json_err, json_ok, merge_payload

_log = get_logger()

#: 记录解析不出群时对外的话 —— 前端直接显示它们。
#:
#: 刻意分成三句：① 没给 record_id；② 记录根本不存在；③ 记录存在但还没绑群。
#: 原来②③共用一句，排查时会误导 —— 一个不存在的 record_id 看起来像
#: "群还没绑定"，实际是前端拿了个过期/错误的 id，改法完全不同。
_MISSING_ID = "缺少 record_id，取不到群信息"
_NO_RECORD = "面板上没有这条绑定记录（可能已被移除），请刷新页面"
_NOT_BOUND = "这条记录还没落到具体群（先在目标群里发一次绑定码），取不到群信息"


def _pick(source: Mapping[str, Any], *names: str, default: Any = "") -> Any:
    """按候选键名取第一个非空值 —— 上游字段名微调时这里不崩。"""
    for name in names:
        value = source.get(name)
        if value not in (None, ""):
            return value
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_group_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造群资料相关的写 handler（路由名 → 协程函数）。"""

    def _service(name: str) -> Any:
        return services.get(name)

    def _missing(what: str, status: int = 503) -> Any:
        return json_err(f"{what} 不可用（可能未装配或存储未初始化）", status)

    async def groups_info(**kw: Any) -> Any:
        """取一次群资料。成功与**降级**都是 200；只有参数本身错才 400。"""
        group_meta = _service("group_meta")
        if group_meta is None:
            return _missing("群资料")
        bindings = _service("bindings")
        if bindings is None:
            return _missing("群绑定")

        data = merge_payload(await json_body(default={}), kw)
        record_id = str(data.get("record_id") or "").strip()
        if not record_id:
            # 调用方压根没给 id —— 这是参数缺失，不是"记录没绑定"
            return json_err(_MISSING_ID, 400)

        lister = getattr(bindings, "list_records", None)
        if not callable(lister):
            return _missing("群绑定")
        try:
            rows = list(await lister())
        except Exception as exc:
            return json_err(f"查询绑定失败：{type(exc).__name__}", 503)

        hit = [r for r in rows if str(r.get("code_hash") or "") == record_id]
        if not hit:
            # 记录根本不存在：给的是过期/错误的 id，与"还没绑定"是两回事
            return json_err(_NO_RECORD, 400)
        group_ref = str(hit[0].get("group_ref") or "")
        if not group_ref:
            # 记录存在但尚未落到具体群（待绑定）—— 让用户去目标群发绑定码
            return json_err(_NOT_BOUND, 400)

        refresher = getattr(group_meta, "refresh", None)
        if not callable(refresher):
            return _missing("群资料")
        try:
            record = await refresher(group_ref)
        except Exception as exc:
            # 端口约定不抛异常；真抛了也不能让面板点一下就崩 —— 记下并如实回报
            _log.warning("[N-Guard] 取群信息失败：%s", type(exc).__name__)
            record = {}
        if not isinstance(record, Mapping):
            record = {}

        view: Mapping[str, Any] = {}
        describe = getattr(group_meta, "describe", None)
        if callable(describe):
            try:
                described = describe(record)
                if isinstance(described, Mapping):
                    view = described
            except Exception as exc:
                _log.warning("[N-Guard] 解析群资料失败：%s", type(exc).__name__)

        role = str(_pick(record, "member_role", default=""))
        return json_ok(
            {
                "code": str(
                    _pick(record, "code", default=_pick(view, "code", default=""))
                ),
                "hint": str(
                    _pick(
                        record,
                        "hint",
                        "detail",
                        default=_pick(view, "hint", default=""),
                    )
                ),
                "recv_msg_setting": str(_pick(record, "recv_msg_setting", default="")),
                "recv_msg_hint": str(_pick(view, "recv_hint", default="")),
                "name": str(_pick(record, "name", default="")),
                "member_num": _as_int(_pick(record, "member_num", default=0), 0),
                "member_role": role,
                "member_role_label": member_role_label(role),
                # 如实转达"这是缓存结果"与"有多少秒了" —— 面板要据此提示用户，
                # 而不是让人以为刚查过（服务层已经如实返回，这里别在半路丢掉）。
                "cached": bool(_pick(record, "cached", default=False)),
                "age_seconds": round(
                    float(_pick(record, "age_seconds", default=0) or 0), 1
                ),
            }
        )

    async def groups_template_save(**kw: Any) -> Any:
        """保存「新群默认模板」—— 群级字段的默认层（见 infra/grouptemplate.py）。

        语义只有一条，也是用户在面板上唯一需要看懂的规则：
        **只影响没单独设置过该项的群；已经单独设过的群不受影响。**

        零信任 + 禁止假成功：字段名 / 取值逐项校验，`saved` 与 `failed`
        如实回报；模板项数超上限整单拒绝（理由可读）。保存后台内**立即热生效**，
        不需要重启。
        """
        policies = _service("group_policies")
        if policies is None:
            return _missing("群配置")
        data = merge_payload(await json_body(default={}), kw)
        fields = data.get("fields")
        if not isinstance(fields, Mapping) or not fields:
            return json_err("fields 必须是非空对象")
        saver = getattr(policies, "save_template", None)
        if not callable(saver):
            return _missing("默认模板写入")
        previous = getattr(policies, "template", None)
        try:
            saved, errors = await saver(dict(fields))
        except Exception as exc:
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        if saved and previous != getattr(policies, "template", None):
            # 未单独设置模型、图片上限等字段的群会立即使用新模板。
            drop_dedup_cache(services)
        # 保存失败时保留原来的缓存并返回具体原因。
        #: 另外给一份结构化说明（中文名 / 范围 / 你填的值 / 去哪改）——
        #: 模板页与群配置页共用同一套排版逻辑。
        return json_ok({
            "saved": int(saved),
            "failed": errors,
            "failed_detail": describe_failures(errors, fields),
        })

    async def groups_reset(**kw: Any) -> Any:
        """清空某个群（或**全部群**）的配置覆盖 —— 让它回到「新群默认模板」。

        为什么需要这个入口（用户 2026-10-03 当场质问过）：

        > 「为什么删了群，他妈没有删掉那个配置库？」

        绑定（``group_bindings``）与配置（``group_policies``）是**两套数据**，
        删绑定时不会连带删配置 —— 于是"删掉再重新绑定"会**继承旧配置**，
        新群该有的"按默认模板"完全没发生。这个接口就是那个缺失的出口：
        清掉覆盖之后，该群未设置的所有项都跟随默认模板。

        ⚠️ **必须重载内存快照** —— 策略层是同步接口（不能每条消息查库），
        它读的是启动时载入的那份；只删库不重载，界面会"删了但还在生效"。

        参数：``{"group_ref": "..."}`` 清一个群；``{"all": true}`` 清全部。
        """
        policies = _service("group_policies")
        store = _service("store")
        if policies is None or store is None:
            return _missing("群配置")
        data = merge_payload(await json_body(default={}), kw)
        want_all = bool(data.get("all"))
        group_ref = str(data.get("group_ref") or "").strip()
        if not want_all and not group_ref:
            return json_err("要么给 group_ref，要么 all=true")

        refs: list[str] = []
        if want_all:
            lister = getattr(store, "list_group_policies", None)
            if not callable(lister):
                return _missing("群配置读取")
            try:
                rows = list(await lister())
            except Exception as exc:
                return json_err(f"读取群配置失败：{type(exc).__name__}", 503)
            refs = sorted({str(r.get("group_ref") or "") for r in rows if r.get("group_ref")})
        else:
            refs = [group_ref]

        removed = 0
        for ref in refs:
            try:
                # field 传空串 = 删该群的**全部覆盖**（存储层既有语义）
                removed += int(await store.unset_group_policy(ref))
            except Exception as exc:
                _log.warning("[N-Guard] 清空群配置失败（%s）：%s", ref[:12], type(exc).__name__)
        if removed:
            drop_dedup_cache(services, "" if want_all else group_ref)

        # ⚠️ 删完必须重载内存快照，否则"删了却还在生效"
        reloaded = 0
        loader = getattr(policies, "reload", None)
        if callable(loader):
            try:
                reloaded = int(await loader() or 0)
            except Exception as exc:
                _log.warning("[N-Guard] 重载群配置快照失败：%s", type(exc).__name__)

        # 如实回报（禁止假成功）：删了几条、涉及几个群、重载后还剩几条
        return json_ok(
            {
                "removed": removed,
                "groups": len(refs),
                "reloaded": reloaded,
                "all": want_all,
            }
        )

    return {
        "groups/info": groups_info,
        "groups/template/save": groups_template_save,
        "groups/reset": groups_reset,
    }


__all__ = ["build_group_handlers"]
