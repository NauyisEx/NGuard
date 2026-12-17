"""面板「高级文本资产」的读写（v0.69.0）—— 目前只有「繁简补充表」。

职责边界
--------
* 数据落在 ``user_assets`` 表（键 ``zh_variants``，原文文本）—— 读写由
  :mod:`infra.storage_user_assets` 提供，本模块**不直接碰 SQL**；
* **逐行校验只有一份实现**：解析规则在 :func:`core.zh_variants.parse_lines`
  （空行/``#`` 注释忽略、其余必须「繁 简」两个单字），运行时读表用的也是它。
  本模块只负责「回显 / 保存 / 让匹配器立即生效」，不另写一套解析；
* 保存成功后调 :meth:`infra.wordlist.WordMatcher.set_extra_text` 立即生效
  （与启动时 ``wordlist_feature._load_user_variants`` 注入的是同一个落点）。

失败语义（面板契约，见 ``pages/console/app.js`` 的 ``buildUserAssetEditor``）
--------------------------------------------------------------------------
* **格式错误**：``saved=False`` + ``errors[{line,text,reason}]``，**不保存**；
  这是"业务结果"，handler 用 ``json_ok`` 返回（前端要逐行标出来）；
* **请求/依赖错误**（未知键、value 不是字符串、超体积、存储不可用、写入失败）：
  带 ``fatal=True``，handler 转成 ``json_err``（前端只显示一句可行动的原因）；
* 读不到资产（无表/未初始化）⇒ ``value=""``、``pairs=0``、``error=""``
  —— 设置页照常给出空编辑器，保存时才暴露存储问题。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import zh_variants
from core.log import get_logger
from infra.storage_user_assets import ASSET_ZH_VARIANTS

_log = get_logger()

#: 面板目前只允许编辑这一个资产键。刻意做成**白名单**而不是"任意文本文件管理器"：
#: 每个资产都要有自己的校验与生效路径（繁简表要喂给 ``WordMatcher``），
#: 放开成通用接口会让人以为"随便存点什么都行"，而实际谁也不会去读。
SUPPORTED_KEYS: tuple[str, ...] = (ASSET_ZH_VARIANTS,)

#: 原文体积上限（UTF-8 字节）。200KB ≈ 十几万组映射，远超实际需要 ——
#: 上限只防"误粘贴一整本词典"把面板请求与 SQLite 行撑爆。
MAX_VALUE_BYTES = 200 * 1024

#: 一次最多回传多少个错误行。输入上限 200KB 时最坏可有十万行错误 ——
#: 全部塞进响应会把面板 DOM 和网络撑爆；截断但**如实给出总数**
#: （``error_count``），前端可据此显示"共 N 行，仅列前 M 行"。
MAX_ERRORS = 200

#: 设置页回显的标题与说明。
#: ⚠️ 前端会检查 ``hint`` 是否同时包含 "320" 与 "OpenCC" 来决定要不要再补一段
#: 通用说明（见 ``pages/console/app.js`` 的 ``buildUserAssetEditor``）——
#: 这两点必须写进 hint，否则设置页会出现两段几乎相同的话。
_TITLE = "繁简补充表"
_HINT = (
    "这里是补充 / 覆盖表，不是全量 OpenCC：插件内置约 320 组常用繁简字，"
    "这里只填内置表里没有、或需要覆盖的转换。"
    "每行写「繁 简」两个单字（中间用空格分隔）；「#」开头的行是注释；"
    "空行忽略；保存后立即生效。"
)


def _store_of(services: Any) -> Any:
    return services.get("store") if isinstance(services, Mapping) else None


def _wordlist_of(services: Any) -> Any:
    return services.get("wordlist") if isinstance(services, Mapping) else None


async def build_user_assets(services: Any) -> list[dict[str, Any]]:
    """设置页的 ``user_assets`` 数据（数组，每项一个可编辑资产）。

    返回项的形状（**前端契约，字段一个都不能少**）::

        {"key", "title", "hint", "value", "pairs", "error"}

    * ``value`` 是 DB 里的**原文**（不解析后再拼回去 —— 用户输入有错时要能原样改）；
    * ``pairs`` 是解析成功的**去重对数**（``繁`` 重复时后写的覆盖前写的）；
    * ``error`` 是第一条格式错误的摘要（空串 = 没有错误 / 还没有内容）。
    """
    value = ""
    store = _store_of(services)
    getter = getattr(store, "get_user_asset", None)
    if callable(getter):
        try:
            value = str(await getter(ASSET_ZH_VARIANTS) or "")
        except Exception as exc:  # noqa: BLE001 - 读失败只影响回显，不阻塞设置页
            _log.warning("[N-Guard] 读取繁简补充表失败（按空表回显）：%s", type(exc).__name__)

    pairs = 0
    error = ""
    try:
        table, errors, _ignored = zh_variants.parse_lines(value)
        pairs = len(table)
        if errors:
            first = errors[0]
            error = f"第 {first['line']} 行：{first['reason']}"
    except Exception as exc:  # noqa: BLE001 - 解析异常不许让设置页整页失败
        error = f"解析失败：{type(exc).__name__}"
    return [
        {
            "key": ASSET_ZH_VARIANTS,
            "title": _TITLE,
            "hint": _HINT,
            "value": value,
            "pairs": pairs,
            "error": error,
        }
    ]


async def save_user_asset(services: Any, payload: Any) -> dict[str, Any]:
    """校验并保存一个用户资产；返回结果字典（handler 据此选 ``json_ok/json_err``）。

    返回字段：
    * ``saved``   是否**真的**写进库（禁止假成功）；
    * ``errors``  格式错误的行 ``[{line,text,reason}]``（空列表 = 全部合法）；
    * ``pairs``   解析成功的去重对数（部分合法时也有值，便于前端显示"能用的有几组"）；
    * ``ignored`` 空行 / 注释行的条数；
    * ``fatal``   ``True`` ⇒ 请求/依赖级错误，handler 用 ``json_err`` 回报；
    * ``message`` 给人看的一句话（fatal 时必填；格式错误时说明"未保存"）；
    * ``applied`` 是否已注入匹配器立即生效（保存成功才有意义）。
    """
    data = payload if isinstance(payload, Mapping) else {}
    result: dict[str, Any] = {
        "saved": False,
        "errors": [],
        "error_count": 0,
        "pairs": 0,
        "ignored": 0,
        "fatal": False,
        "message": "",
        "applied": False,
    }

    key = str(data.get("key") or "").strip()
    if key not in SUPPORTED_KEYS:
        result.update(
            fatal=True,
            message=(
                f"不支持的资产键：{key or '(空)'} —— "
                f"目前只支持 {', '.join(SUPPORTED_KEYS)}"
            ),
        )
        return result

    raw = data.get("value")
    if not isinstance(raw, str):
        result.update(fatal=True, message="value 必须是字符串")
        return result
    size = len(raw.encode("utf-8"))
    if size > MAX_VALUE_BYTES:
        result.update(
            fatal=True,
            message=(
                f"内容过大：{size} 字节（上限 {MAX_VALUE_BYTES} 字节 ≈ 200KB）"
            ),
        )
        return result

    # 逐行校验：与运行时读表共用 core.zh_variants.parse_lines（唯一一份解析规则）。
    table, errors, ignored = zh_variants.parse_lines(raw)
    result.update(
        errors=list(errors[:MAX_ERRORS]),
        error_count=len(errors),
        pairs=len(table),
        ignored=ignored,
    )
    if errors:
        #: 截断只影响"列出多少行"，``error_count`` 永远是真实总数（不许谎报）。
        result["message"] = f"有 {len(errors)} 行格式不对，未保存" + (
            f"（只列出前 {MAX_ERRORS} 行）" if len(errors) > MAX_ERRORS else ""
        )
        return result

    store = _store_of(services)
    saver = getattr(store, "save_user_asset", None)
    if not callable(saver):
        result.update(fatal=True, message="存储不可用（可能未初始化）")
        return result
    try:
        ok = bool(await saver(key, raw))
    except Exception as exc:  # noqa: BLE001 - 存储异常给可行动原因，不 500
        result.update(fatal=True, message=f"写入失败：{type(exc).__name__}")
        return result
    if not ok:
        result.update(fatal=True, message="写入未生效（存储未就绪？）")
        return result
    result["saved"] = True

    # 立即生效：保存完不等重启。失败不推翻"已保存"（平台事实优先），但要如实说。
    matcher = _wordlist_of(services)
    apply_extra = getattr(matcher, "set_extra_text", None)
    if callable(apply_extra):
        try:
            apply_extra(raw)
            result["applied"] = True
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "[N-Guard] 繁简补充表已保存，但注入匹配器失败（重启后生效）：%s",
                type(exc).__name__,
            )
            result["message"] = "已保存；但立即生效失败，重启后生效（详见日志）"
    else:
        _log.warning("[N-Guard] 词表匹配器不支持 set_extra_text，繁简补充表将在重启后生效")
        result["message"] = "已保存；但当前匹配器不支持热更新，重启后生效"
    return result


__all__ = [
    "MAX_ERRORS",
    "MAX_VALUE_BYTES",
    "SUPPORTED_KEYS",
    "build_user_assets",
    "save_user_asset",
]
