"""设置提交的**取值转换与校验** —— 从 ``features/settings_schema.py`` 拆出。

为什么单独成模块：``settings_schema.py`` 已经贴着 400 行预算，而"校验一份提交"
与"字段清单 / 主题分组"本就是两件事。这里只跟一份提交打交道，不碰面板路由、
不碰框架，可以完全脱离 AstrBot 单测。

三条语义是**刻意的选择**，都写在这里，避免以后被"顺手简化"掉：

1. **``null`` 报错，空串才是清空**。非密码键提交 ``null`` 多半是"这个字段压根
   没被提交 / 前端序列化坏了"，把它当成"清空"会**静默抹掉**用户已有的值；
   而 ``""`` 是用户在输入框里真的清空了 —— 那才是清空。两者语义不同，不能混。
2. **密码键的 None / 纯空白 = "不改"**。面板从不回显密码，所以留空不能等于清空，
   否则用户每保存一次页面上任何东西，密码就被抹成空串（旧项目栽过）。
3. **超长字符串拒绝而不是截断**。截断是静默失效 —— 用户以为存进去了，
   实际被砍掉一截还不报错。上限见 :data:`features.settings_meta.MAX_STRING_LEN`。

关于"纯空格的普通文本"：**原样保留**（不做 strip）。这是刻意的 ——
用户可能真的要用空格做分隔（例如某些自定义格式串）。别把它当脏数据清掉，
那也是一种静默改写。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from features.settings_meta import MAX_STRING_LEN, SECRET_KEYS
from features.settings_schema import _iter_schema_fields, load_schema
from features.settings_titles import is_group_scoped
from infra.groupfield_parsers import _parse_concurrency_list

#: 需要**跨项校验**的列表型键 → 校验器（可抛 ``ValueError``，原因原样显示在面板上）。
#:
#: 为什么这道关卡必须设在**保存路径**上：并发额度里"同一个额度组必须同一槽位数"
#: 只有把**整份清单一起看**才知道。单项格式由 ``_parse_concurrency_entry`` 保证，
#: 但 ``a=4@k, b=2@k`` 每一项都合法、合起来却矛盾 —— 运行期只能取最后一条
#: （用户写在前面那个数字被**无声**覆盖）。而运行期**不许抛**（装配/运行期不能因
#: 配置问题中断审核），所以"当场拦下并说清怎么做"只能在这里做。
_LIST_VALIDATORS: Mapping[str, Any] = {
    keys.ADV_JUDGE_MODEL_CONCURRENCY: _parse_concurrency_list,
}


def _cross_check(name: str, value: Any) -> Any:
    """对登记过的列表键跑一次跨项校验；非法即抛 ``ValueError``。**原样返回 value**。"""
    checker = _LIST_VALIDATORS.get(name)
    if checker is not None and value not in (None, "", [], ()):
        checker(value)
    return value


#: 提交里出现"按群配置"的键时的**可操作**错误。
#:
#: 必须告诉用户"去哪改"—— 只说"不支持"等于让人无从下手。
#: 判定依据是唯一的 :func:`features.settings_titles.is_group_scoped` ——
#: 它已经把「schema 键名与群字段名不一致」的几种情况算进去了。
#: ⚠️ 曾经这里直接判 `name in _GROUP_SCOPED`（**精确名**）—— 于是异名键
#: （llm_enable / enable_context_review / advanced.recall_context_max）
#: 会被**接受并写进全局库**，而运行期只认群字段 → 改了不生效。那是假成功。
GROUP_SCOPED_ERROR = (
    "这一项是按群配置的（在「群与绑定」→ 某个群 → 「配置」里改），全局设置页不生效"
)

#: 结构类型：``string`` 类字段收到它们必须**报错**，不能 ``str()`` 之后当文本塞进去。
#: （``list`` 类字段先单独接受 list/tuple，再对这里剩下的 dict/set 报错。）
_STRUCTURAL = (dict, list, tuple, set, frozenset)


def coerce_value(spec: Mapping[str, Any], value: Any) -> Any:
    """把面板传来的值转成 schema 声明的类型。**非法时抛 ValueError**（带可读原因）。"""
    raw_type = str(spec.get("type") or "string")
    if raw_type == "bool":
        if isinstance(value, bool):
            return value
        token = str(value).strip().lower()
        if token in ("1", "true", "on", "yes", "开启", "是", "开"):
            return True
        if token in ("0", "false", "off", "no", "关闭", "否", "关"):
            return False
        raise ValueError(f"要填开关（开启/关闭），收到 {value!r}")
    if raw_type in ("int", "float"):
        try:
            number = float(value) if raw_type == "float" else int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError(f"要填数字，收到 {value!r}") from None
        low, high = spec.get("min"), spec.get("max")
        if isinstance(low, (int, float)) and number < low:
            raise ValueError(f"不能小于 {low}")
        if isinstance(high, (int, float)) and number > high:
            raise ValueError(f"不能大于 {high}")
        return number
    if raw_type == "list":
        if isinstance(value, (list, tuple)):
            items = [str(x).strip() for x in value]
        elif isinstance(value, _STRUCTURAL):
            # dict / set 不是"列表"。旧写法 str() 之后当一项塞进去，
            # 会把 "{'a': 1}" 这种字符串写进库 —— 那是静默污染。
            raise ValueError(f"要填列表，收到的是一段结构（{type(value).__name__}）")
        else:
            text = str(value or "").replace("；", "\n").replace(",", "\n").replace("，", "\n")
            items = [part.strip() for part in text.splitlines()]
        return [item for item in items if item]
    # 其余（schema 里写 string / text 的）都按文本处理。
    if isinstance(value, _STRUCTURAL):
        raise ValueError(f"要填文本，收到的是一段结构（{type(value).__name__}）")
    text = str(value if value is not None else "")
    if len(text) > MAX_STRING_LEN:
        raise ValueError(f"太长了（上限 {MAX_STRING_LEN} 字）")
    return text


def validate(values: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """按 schema 校验一份提交。返回 ``(合法值, {键: 原因})``。

    两类拒绝顺序是刻意的：
    1. **按群配置的键**最先拦下 —— 它们即使类型合法也**不该**在全局页生效，
       要给"去哪改"的提示，而不是静默忽略（静默忽略正是假成功的温床）；
    2. 其余按类型/长度/范围逐项校验，逐项给原因。
    """
    specs: dict[str, Mapping[str, Any]] = {
        dotted: spec for dotted, spec, _group in _iter_schema_fields(load_schema())
    }
    accepted: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key, value in (values or {}).items():
        name = str(key or "").strip()
        if is_group_scoped(name):
            errors[name] = GROUP_SCOPED_ERROR
            continue
        spec = specs.get(name)
        if spec is None:
            errors[name] = "配置里没有这一项"
            continue
        if name in SECRET_KEYS:
            # 密码：None 或 纯空白 都视为"不改"（面板不回显，留空 ≠ 清空）。
            if value is None or str(value).strip() == "":
                continue
        elif value is None:
            # 非密码键的 null：报错。它是"字段没提交 / 序列化坏了"，不是"清空"。
            errors[name] = "这一项不能提交 null；要清空就提交空字符串"
            continue
        try:
            accepted[name] = _cross_check(name, coerce_value(spec, value))
        except ValueError as exc:
            errors[name] = str(exc)
    return accepted, errors


__all__ = ["GROUP_SCOPED_ERROR", "coerce_value", "validate"]
