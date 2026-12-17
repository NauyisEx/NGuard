"""面板「群成员」页的路由 handler。

从 ``features/webui_feature.py`` 拆出（那支贴着 400 行预算，新东西必须拆出去 ——
与 ``webui_raw_routes`` / ``webui_purge_routes`` 同一个理由）。

两个接口：

* ``GET  members/list``  —— 只读：按群列成员 + 群清单 + 边界说明；
* ``POST members/exempt`` —— **写**：批量把选中的成员加入/移出本群免审。

⚠️ ``members/exempt`` 是本插件里**少数会影响审核行为**的写操作
（被设为免审的人**不再被审核**）。所以：

* 参数必须写清 ``group_ref``（只影响一个群，不会顺手改全局）；
* 返回体必须**如实**给出 added / removed / skipped —— 勾了 10 个人、
  7 个本来就免审时，"成功"两个字会让人以为新加了 10 个；
* 失败要给**能照着做的原因**（例如"该群未开启分群配置"），
  而不是一句"保存失败"。
"""

from __future__ import annotations

from typing import Any, Mapping

from features.webui_io import (
    json_body,
    json_err,
    json_ok,
    merge_payload,
    pick_param,
)
from features.webui_members_view import build_members_page, set_exempt


def build_member_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造群成员页的两个 handler（路由名 → 协程函数）。"""

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        """薄封装到共用实现。

        原先这里与 ``webui_raw_routes`` **各写了一份**同样逻辑的私有函数，
        于是新增 GET 路由时 ``webui_ops_routes`` 漏了一份 —— 用户报
        「选群后跳回未选择」。抽成 ``webui_io.pick_param`` 后只有一个正确写法。
        """
        return pick_param(kw, name, default)

    async def members_list(**kw: Any) -> Any:
        """按群列成员（只读）。未选群时只回群清单。"""
        try:
            return json_ok(
                await build_members_page(
                    services,
                    group_ref=str(_pick(kw, "group_ref") or "").strip(),
                    limit=_pick(kw, "limit", 200),
                    offset=_pick(kw, "offset", 0),
                    query=str(_pick(kw, "q") or "").strip(),
                    role=str(_pick(kw, "role") or "").strip(),
                )
            )
        except Exception as exc:
            return json_err(f"读取群成员失败：{type(exc).__name__}")

    async def members_exempt(**kw: Any) -> Any:
        """批量设置免审。参数问题 → 400 并说清缺什么。"""
        data = merge_payload(await json_body(default={}), kw)
        group_ref = str(data.get("group_ref") or "").strip()
        if not group_ref:
            return json_err("group_ref 不能为空（要设置哪个群）", 400)

        # 前端传 refs 数组；也容忍手工调用时传逗号分隔的字符串
        raw_refs: Any = data.get("refs")
        if isinstance(raw_refs, str):
            refs = [x for x in (t.strip() for t in raw_refs.replace("，", ",").split(",")) if x]
        elif isinstance(raw_refs, (list, tuple)):
            refs = list(raw_refs)
        else:
            refs = []

        action = str(data.get("action") or "add").strip().lower()
        try:
            result = await set_exempt(
                services, group_ref=group_ref, refs=refs, action=action
            )
        except Exception as exc:
            return json_err(f"设置免审失败：{type(exc).__name__}", 503)

        if not result.get("ok"):
            return json_err(
                str(result.get("error") or "设置未生效")
                + (f"（{result.get('hint')}）" if result.get("hint") else ""),
                400,
            )
        return json_ok(result)

    return {"members/list": members_list, "members/exempt": members_exempt}


__all__ = ["build_member_handlers"]
