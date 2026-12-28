"""面板后端的**写**操作 handler —— 从 ``features/webui_feature.py`` 拆出（那支超了行数上限）。

拆分边界按「**读**」与「**写**」划：

* ``webui_views.py``：只读的数据构造（纯函数，可脱离框架单测）；
* 本模块：会**改数据**的 handler；
* ``webui_feature.py``：注册与装配。

为什么把"写"单独拎出来：这个项目里对写操作的要求最严 ——
必须如实回报"是否真的改了"（禁止假成功）、必须给出**具体**的失败原因
（禁止"操作失败"四个字了事）。它们集中在一处，才好一起审。

handler 由 :func:`build_write_handlers` 用 ``services`` 闭包生成，
因此函数体与原先**逐字一致**，只是换了个文件。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.log import get_logger
from features.cache_feature import CACHE_CONFIG_KEYS, configure_cache, drop_dedup_cache
from features.context_feature import CONTEXT_CONFIG_KEYS, configure_history
from features.webui_group_actions import build_group_handlers
from features.webui_image_actions import build_image_handlers
from features.settings_feedback import describe_advisories, describe_failures, one_line
from features.webui_io import json_body, json_err, json_ok, merge_payload

_log = get_logger()


def _on_wordlist_changed(services: Mapping[str, Any]) -> None:
    """词表写入成功后：**清掉过期的复读缓存**，并让匹配立刻生效。绝不抛异常。

    为什么词表写入也**必须**清复读缓存（2026-10-04 真机故障）
    --------------------------------------------------------
    复读缓存缓存的是"**这条内容判定通过**"。词表是判定依据之一 ——
    一条内容如果因为"词表里没有能匹配它的词"被判通过并进了缓存，
    **即使随后把词补进词表**，同样的内容仍会被当成"已判过、不违规"
    直接略过（``dedup_hit``），新词永远不生效。

    真机经过：用户把词表里的词拼错（词表里配的词与实际发的差一个字母），
    第一条被判通过并写入缓存，之后同内容全部 ``dedup_hit`` 跳过 ——
    用户看到的现象是"改了词表也没用"。

    这与 :func:`settings_save` / 群配置保存的口径**必须一致**：
    ``drop_dedup_cache`` 的文档已把"词表"列为判定依据之一，
    但词的增/删/导入这三个路口此前**漏接了** —— 本条即补上。

    顺带调 ``WordMatcher.invalidate()``：词表版本号有 5 秒本地缓存，
    不清的话"刚加的词"最多 5 秒内不生效 —— 用户加完立刻发测试消息
    会看到"没反应"，又是一次误导。
    """
    drop_dedup_cache(services)
    for service_name in ("wordlist", "regex_rules"):
        matcher = services.get(service_name) if isinstance(services, Mapping) else None
        invalidate = getattr(matcher, "invalidate", None)
        if callable(invalidate):
            try:
                invalidate()
            except Exception as exc:
                _log.warning("[N-Guard] 刷新本地规则缓存失败（%s，已忽略）：%s", service_name, type(exc).__name__)


def build_write_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造全部写操作的 handler（路由名 → 协程函数）。"""

    def _service(name: str) -> Any:
        return services.get(name)

    def _missing(what: str, status: int = 503) -> Any:
        """依赖未就绪 —— 用 503 而不是 500。"""
        return json_err(f"{what} 不可用（可能未装配或存储未初始化）", status)

    async def settings_save(**kw: Any) -> Any:
        """保存设置：**校验 → 写库 → 就地生效**，逐项如实回报。

        三条不能省的：

        1. 按 schema 校验（类型/范围），非法的**逐项给原因**，不是笼统"失败"；
        2. 写进**我们自己的库**（不再依赖 AstrBot 那页），成功后
           ``settings.replace_values`` **就地**更新同一个 Settings 实例 ——
           所有持有它的服务立刻看到新值；
        3. 有些键是**构造期捕获**的，改了必须重启 —— 如实回报，
           不标注的话用户改完以为生效了。
        """
        settings = _service("settings")
        store = _service("store")
        if settings is None or store is None:
            return _missing("配置")
        from features.settings_schema import RESTART_REQUIRED
        from features.settings_validate import validate

        data = merge_payload(await json_body(default={}), kw)
        values = data.get("values")
        if not isinstance(values, dict) or not values:
            return json_err("values 必须是非空对象")

        accepted, errors = validate(values)
        #: ★ v0.67.2：失败原因再给一份**结构化**的（中文名 / 范围 / 你填的值 / 去哪改 /
        #: 为什么有这个上限），前端照着排版即可 —— 不再让用户对着 `advanced.xxx` 干瞪眼。
        #: `failed` 原样保留（老前端 / 日志 / 测试都用它）。
        failed_detail = describe_failures(errors, values)
        if not accepted:
            return json_err(
                "没有可保存的项：" + "；".join(one_line(v) for v in failed_detail.values())
            )

        try:
            saved = int(await store.save_settings(accepted))
        except Exception as exc:
            return json_err(f"写入失败：{type(exc).__name__}", 503)
        if not saved:
            return json_err("写入未生效（存储未就绪？）", 503)

        # 就地更新：同一个 Settings 实例，所有持有者立即看到新值。
        #
        # 基线取 ``settings.as_dict()``（该实例的**全部**现值）而不是 schema 快照：
        # 快照现在只含"面板可见的键"，直接 replace 会把按群配置的键一并从实例里
        # 抹掉。合并现值再叠加本次提交，才是"只改提交的那些键"。
        merged = {**settings.as_dict(), **accepted}
        settings.replace_values(merged)
        dedup = _service("dedup")
        history = _service("history")
        if accepted.keys() & set(CACHE_CONFIG_KEYS) and callable(getattr(dedup, "configure", None)):
            configure_cache(dedup, settings)
        if accepted.keys() & set(CONTEXT_CONFIG_KEYS) and callable(getattr(history, "configure", None)):
            configure_history(history, settings)
        if keys.ADV_WORDLIST_MAX_WORDS_PER_LIST in accepted:
            matcher = _service("wordlist")
            invalidate = getattr(matcher, "invalidate", None)
            if callable(invalidate):
                try:
                    invalidate()
                except Exception as exc:
                    _log.warning("[N-Guard] 刷新词表缓存失败（%s）", type(exc).__name__)
        # 判定依据（阈值 / 词表 / 插件级提示词）变了 → 复读缓存立刻过期。
        # 不清的话，旧内容会被当成「已判过、不违规」直接略过，新依据永远不生效。
        drop_dedup_cache(services)

        # 诚实标注：构造期捕获的键必须重启
        needs_restart = sorted(k for k in accepted if k in RESTART_REQUIRED)
        #: ★ v0.67.3：**超过建议值不算失败** —— 已经存进去了，这里只负责提醒。
        #: 与 `failed` 分开两套字段（名字也分开），前端才不可能把它们排成同一种红字。
        advised_detail = describe_advisories(accepted)
        return json_ok(
            {
                "saved": saved,
                "failed": errors,
                "failed_detail": failed_detail,
                "needs_restart": needs_restart,
                "advised": {
                    k: f"已按 {v['value']} 保存，超过建议值 {v['recommend_max']}"
                    for k, v in advised_detail.items()
                },
                "advised_detail": advised_detail,
            }
        )

    async def bindings_create(**kw: Any) -> Any:
        """**在面板里生成绑定码** —— 这是旧版面板最实用的一个功能。

        面板本身是受鉴权的后台，所以在这里返回码是安全的
        （群里发命令才会泄露给群成员）。
        """
        service = _service("bindings")
        if service is None:
            return _missing("群绑定")
        data = merge_payload(await json_body(default={}), kw)
        label = str(data.get("label") or "").strip()
        declared = str(data.get("declared_no") or "").strip()
        if not label:
            return json_err("备注不能为空")
        create = getattr(service, "create", None)
        if not callable(create):
            return _missing("群绑定创建")
        try:
            code = await create(label=label, declared_no=declared, created_by="panel")
        except Exception as exc:
            return json_err(f"生成失败：{type(exc).__name__}", 503)
        if not code:
            return json_err("生成失败（存储未就绪或备注为空）", 503)
        return json_ok({"code": code, "label": label, "declared_no": declared})
    async def bindings_revoke(**kw: Any) -> Any:
        """撤销一条绑定 —— 优先按 ``record_id``，兼容按 ``label``。

        ⚠️ 两个必须在实现里绕开的坑：

        1. **待绑定（pending）的记录没有 ``group_ref``**（是空串）——
           早先这里只按 ``group_ref`` 撤销，于是对 pending 记录
           "撤销 0 条却返回成功"，面板上表现为**点了没反应**。
           它唯一的身份是库主键 ``code_hash``，所以必须走 ``revoke_record``。
        2. **备注可以重复**。按 ``label`` 撤销会一次带走所有同名记录，
           所以面板传 ``record_id`` 时就只撤那一条。
        """
        service = _service("bindings")
        if service is None:
            return _missing("群绑定")
        data = merge_payload(await json_body(default={}), kw)
        record_id = str(data.get("record_id") or "").strip()
        label = str(data.get("label") or "").strip()
        if not record_id and not label:
            return json_err("record_id 与 label 至少要给一个")

        revoke_record = getattr(service, "revoke_record", None)
        records = getattr(service, "list_records", None)
        if not callable(revoke_record) or not callable(records):
            return _missing("群绑定撤销")

        try:
            rows = list(await records())
        except Exception as exc:
            return json_err(f"查询失败：{type(exc).__name__}", 503)

        if record_id:
            targets = [r for r in rows if str(r.get("code_hash") or "") == record_id]
            if not targets:
                return json_err("没找到这条绑定（可能已经被撤销）", 404)
        else:
            targets = [r for r in rows if str(r.get("label") or "") == label]
            if not targets:
                return json_err(f"没有找到备注为「{label}」的绑定", 404)

        removed = 0
        for row in targets:
            digest = str(row.get("code_hash") or "")
            ref = str(row.get("group_ref") or "")
            try:
                removed += int(
                    await revoke_record(code_hash=digest, group_ref="" if digest else ref)
                )
            except Exception as exc:
                _log.warning(
                    "[N-Guard] 撤销绑定失败（已跳过该条）：%s", type(exc).__name__
                )
                continue
        # 如实回报条数：0 就是 0，前端据此显示"未产生变化"（禁止假成功）
        return json_ok({"removed": removed, "matched": len(targets)})
    async def groups_config(**kw: Any) -> Any:
        """保存**某个群**的配置（每群一份配置）。

        定位这个群有两种方式：
        * ``record_id``（列表面板给的就是它）—— 服务端自己查成 ``group_ref``，
          这样完整的群标识不必发到前端；
        * 直接给 ``group_ref``。

        **待绑定（pending）的记录没有 group_ref**，也就无处可配 ——
        这时明确报 409 并说明该怎么做，而不是"保存成功但没生效"。
        """
        policies = _service("group_policies")
        bindings = _service("bindings")
        if policies is None:
            return _missing("群配置")
        data = merge_payload(await json_body(default={}), kw)
        record_id = str(data.get("record_id") or "").strip()
        group_ref = str(data.get("group_ref") or "").strip()
        fields = data.get("fields")
        if not isinstance(fields, dict):
            return json_err("fields 必须是一个对象")
        if not fields:
            return json_err("fields 是空的，没有要保存的内容")

        if not group_ref:
            if not record_id or bindings is None:
                return json_err("record_id 或 group_ref 至少要给一个")
            try:
                rows = list(await bindings.list_records())
            except Exception as exc:
                return json_err(f"查询绑定失败：{type(exc).__name__}", 503)
            hit = [r for r in rows if str(r.get("code_hash") or "") == record_id]
            if not hit:
                return json_err("没找到这条绑定", 404)
            group_ref = str(hit[0].get("group_ref") or "")
            if not group_ref:
                return json_err(
                    "这条绑定还没落到具体群：请先在目标群里发一次绑定码，"
                    "等它变成「已绑定」再回来配置。",
                    409,
                )

        saver = getattr(policies, "set_many", None)
        if not callable(saver):
            return _missing("群配置写入")
        try:
            saved, errors = await saver(group_ref, fields)
        except Exception as exc:
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        # 判定依据（**本群提示词** / 阈值 / 词表）变了 → 清掉复读缓存，
        # 让之前被略过的内容重新送审。只清本群，不动别的群。
        if saved:
            drop_dedup_cache(services, group_ref)
        # 如实回报：哪几项成功、哪几项为什么没成（禁止假成功）
        #: 结构化说明同 settings/save：中文名 + 范围 + 你填的值 + 去哪改。
        return json_ok(
            {
                "saved": saved,
                "failed": errors,
                "failed_detail": describe_failures(errors, fields),
                "configured": bool(getattr(policies, "is_configured", lambda _g: False)(group_ref)),
            }
        )

    async def cache_clear(**kw: Any) -> Any:
        """一键清除复读去重缓存 —— 让之前被略过的内容重新送审。

        为什么面板需要这个按钮（用户 2026-10-04 明确要求）
        --------------------------------------------------
        复读缓存缓存的是"**这条内容判定通过**"。判定依据一变（提示词 / 阈值 / 词表 /
        黑名单），那份缓存就过期成了错的：同样的内容会被当成"已判过、不违规"
        直接略过，**新依据永远不生效**。

        绝大部分路口已经在保存时自动清了（见 ``drop_dedup_cache`` 的调用点），
        但**总会有我们没枚举到的情形** —— 那时候人需要一个"直接重来"的出口。
        这就是那个出口。清掉只是让它们**重新判一次**，不改任何配置。
        """
        if _service("dedup") is None:
            return _missing("复读缓存")
        data = merge_payload(await json_body(default={}), kw)
        group_ref = str(data.get("group_ref") or "").strip()
        removed = int(drop_dedup_cache(services, group_ref))
        return json_ok({"cleared": removed, "scope": group_ref or "all"})

    async def bindings_delete(**kw: Any) -> Any:
        """**移除**一条已失效的绑定记录（清理面板上的死行）。

        与撤销的分工：

        * **撤销**是终态，保留一行"已撤销"作为审计痕迹；
        * **移除**是真删掉 —— 只允许删已经撤销 / 还没生效的记录。

        生效中的绑定**删不掉**（存储层写死了 ``status != 'bound'``）。
        在这里先判一次是为了给出**可读的原因**：直接删会返回 0，
        调用方只能看到"没删掉"、**看不到原因**。
        """
        service = _service("bindings")
        if service is None:
            return _missing("群绑定")
        data = merge_payload(await json_body(default={}), kw)
        record_id = str(data.get("record_id") or "").strip()
        if not record_id:
            return json_err("record_id 不能为空")

        remover = getattr(service, "delete_record", None)
        records = getattr(service, "list_records", None)
        if not callable(remover) or not callable(records):
            return _missing("群绑定清理")
        try:
            rows = list(await records())
        except Exception as exc:
            return json_err(f"查询失败：{type(exc).__name__}", 503)
        hit = [r for r in rows if str(r.get("code_hash") or "") == record_id]
        if not hit:
            return json_err("没找到这条绑定（可能已经被移除）", 404)
        if str(hit[0].get("status") or "") == "bound":
            return json_err(
                "这条绑定还在生效中：请先「撤销」，再「移除」。", 409
            )
        try:
            removed = int(await remover(code_hash=record_id))
        except Exception as exc:
            return json_err(f"移除失败：{type(exc).__name__}", 503)
        if not removed:
            return json_err("没有可移除的记录", 404)
        return json_ok({"removed": removed})

    return {
        "settings/save": settings_save,
        "bindings/create": bindings_create,
        "bindings/revoke": bindings_revoke,
        "bindings/delete": bindings_delete,
        "groups/config": groups_config,
        "cache/clear": cache_clear,
        # 群资料取数（200 降级 / 400 参数错）与图片黑名单增删
        # —— 逻辑各自拆到独立模块，避免本文件超出 400 行预算。
        **build_group_handlers(services),
        **build_image_handlers(services),
    }


__all__ = ["build_write_handlers"]