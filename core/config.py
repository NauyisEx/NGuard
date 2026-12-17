"""配置读取层 —— **永不抛异常**。

设计要点
--------
1. **默认值由内部 ``features/settings_schema.json`` 提供**。本模块只做「类型兜底」，
   不重复定义业务默认值 —— 否则面板显示的值和代码实际用的值会漂移，
   这是旧项目反复出问题的地方。
2. **类型不符 → 回退默认值 + 记一条告警**，绝不静默。旧项目最惨痛的一课是
   「读失败静默降级为默认值」把「配置没生效」伪装成了「没配置」。
3. **支持平铺点号路径**（``"advanced.api_timeout_seconds"``），
   与面板 ``values`` 同键空间，面板可以直接读写，无需再做一层映射。
4. 只依赖标准库，因此可以脱离 AstrBot 单测。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Sequence

#: 宽松拆分用的分隔符（英文逗号 / 分号 / 空白 / 中文逗号顿号 / 换行）。
_LOOSE_SEPARATORS = ",;\u3001\uFF0C \t\r\n"

_TRUE_WORDS = frozenset({"1", "true", "yes", "y", "on", "enable", "enabled", "是", "开", "启用"})
_FALSE_WORDS = frozenset({"0", "false", "no", "n", "off", "disable", "disabled", "否", "关", "关闭"})


class Settings:
    """一份不可变的配置快照视图。

    Args:
        values: 扁平或嵌套的配置字典。两种形态都支持：
            ``{"advanced": {"api_timeout_seconds": 10}}`` 与
            ``{"advanced.api_timeout_seconds": 10}`` 等价。
        on_warn: 收到非法配置时的回调（用于把告警冒泡到面板与日志）。
    """

    __slots__ = ("_values", "_on_warn", "_warnings", "_callback_failures")

    def __init__(
        self,
        values: Mapping[str, Any] | None = None,
        *,
        on_warn: Callable[[str], None] | None = None,
    ) -> None:
        self._values: dict[str, Any] = dict(values or {})
        self._on_warn = on_warn
        self._warnings: list[str] = []
        self._callback_failures: list[str] = []

    # -- 告警 ---------------------------------------------------------------

    def _warn(self, message: str) -> None:
        if message not in self._warnings:
            self._warnings.append(message)
        if self._on_warn is not None:
            try:
                self._on_warn(message)
            except Exception as exc:
                # 告警回调失败不影响取值，但**必须留痕** ——
                # 静默吞掉会让"面板上看不到配置告警"变成一个查不出来的问题。
                self._callback_failures.append(type(exc).__name__)

    def callback_failures(self) -> tuple[str, ...]:
        """返回告警回调失败的记录（诊断用）。"""
        return tuple(self._callback_failures)

    def warnings(self) -> tuple[str, ...]:
        """返回本次会话累积的配置告警（去重、保序）。"""
        return tuple(self._warnings)

    # -- 原始访问 -----------------------------------------------------------

    def lookup(self, path: str) -> tuple[Any, bool]:
        """按点号路径查找原始值。

        Returns:
            ``(值, 是否存在)``。支持「先按平铺键精确命中，再逐级下沉」，
            因此面板传扁平键、配置文件存嵌套结构都能取到。
        """
        if not isinstance(path, str) or not path:
            return None, False
        if path in self._values:
            return self._values[path], True
        current: Any = self._values
        for part in path.split("."):
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            else:
                return None, False
        return current, True

    def replace_values(self, values: Mapping[str, Any] | None) -> int:
        """**就地**替换全部取值。返回写入的键数。面板保存配置后调它。

        为什么要就地改而不是换一个新对象：``Settings`` 实例被很多服务持有
        （策略层、通知器、去重、词表…）。换新对象只会让"之后新读的地方"看到新值，
        老持有者拿的还是旧的 —— 那种"一半生效一半没生效"的状态最难查。
        就地更新保证**所有持有者同时看到新值**。

        ⚠️ 但构造期就把值**捕获成字段**的几处（去重容量 / TTL 等）不会自动变，
        那些必须重启。面板上会明确标注哪些"改完要重启"。
        """
        if not isinstance(values, Mapping):
            return 0
        self._values.clear()
        self._values.update(dict(values))
        self._warnings.clear()
        return len(self._values)

    def raw(self, path: str, default: Any = None) -> Any:
        value, found = self.lookup(path)
        return value if found else default

    def has(self, path: str) -> bool:
        return self.lookup(path)[1]

    # -- 类型化访问 ---------------------------------------------------------

    def get_bool(self, path: str, default: bool = False) -> bool:
        value, found = self.lookup(path)
        if not found or value is None:
            return bool(default)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            token = value.strip().lower()
            if token in _TRUE_WORDS:
                return True
            if token in _FALSE_WORDS:
                return False
        self._warn(f"配置项 {path} 不是合法布尔值（{type(value).__name__}），已回退默认值")
        return bool(default)

    def get_int(
        self,
        path: str,
        default: int = 0,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        value, found = self.lookup(path)
        result: int | None = None
        if found and value is not None:
            if isinstance(value, bool):
                # bool 是 int 的子类，但把 True 当 1 用几乎总是配置写错了
                self._warn(f"配置项 {path} 期望整数却拿到布尔值，已回退默认值")
            elif isinstance(value, int):
                result = value
            elif isinstance(value, float) and float(value).is_integer():
                result = int(value)
            elif isinstance(value, str):
                try:
                    result = int(value.strip())
                except (TypeError, ValueError):
                    result = None
        if result is None:
            if found and value is not None:
                self._warn(f"配置项 {path} 不是合法整数（{type(value).__name__}），已回退默认值")
            result = int(default)
        if minimum is not None and result < minimum:
            self._warn(f"配置项 {path} 低于下限 {minimum}，已钳制")
            result = int(minimum)
        if maximum is not None and result > maximum:
            self._warn(f"配置项 {path} 超过上限 {maximum}，已钳制")
            result = int(maximum)
        return result

    def get_float(
        self,
        path: str,
        default: float = 0.0,
        *,
        minimum: float | None = None,
        maximum: float | None = None,
    ) -> float:
        value, found = self.lookup(path)
        result: float | None = None
        if found and value is not None:
            if isinstance(value, bool):
                self._warn(f"配置项 {path} 期望浮点数却拿到布尔值，已回退默认值")
            elif isinstance(value, (int, float)):
                result = float(value)
            elif isinstance(value, str):
                try:
                    result = float(value.strip())
                except (TypeError, ValueError):
                    result = None
        if result is None:
            if found and value is not None:
                self._warn(f"配置项 {path} 不是合法浮点数（{type(value).__name__}），已回退默认值")
            result = float(default)
        if minimum is not None and result < minimum:
            self._warn(f"配置项 {path} 低于下限 {minimum}，已钳制")
            result = float(minimum)
        if maximum is not None and result > maximum:
            self._warn(f"配置项 {path} 超过上限 {maximum}，已钳制")
            result = float(maximum)
        return result

    def get_str(self, path: str, default: str = "") -> str:
        value, found = self.lookup(path)
        if not found or value is None:
            return str(default)
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float, bool)):
            return str(value)
        self._warn(f"配置项 {path} 不是合法字符串（{type(value).__name__}），已回退默认值")
        return str(default)

    # -- 列表访问 -----------------------------------------------------------

    def get_lines(self, path: str, default: Sequence[str] = ()) -> list[str]:
        """按**换行**拆分的词表。

        与 :meth:`get_items` 的区别：本方法保留行内空格，
        因此支持「含空格的短语」条目（例如 ``ignore previous``）。
        """
        value, found = self.lookup(path)
        if not found or value is None:
            return [str(x) for x in default]
        if isinstance(value, str):
            parts = value.splitlines()
        elif isinstance(value, Sequence):
            parts = [str(x) for x in value]
        else:
            self._warn(f"配置项 {path} 不是合法列表（{type(value).__name__}），已回退默认值")
            return [str(x) for x in default]
        return [p.strip() for p in parts if p and p.strip()]

    def get_items(self, path: str, default: Sequence[str] = ()) -> list[str]:
        """按**任意常见分隔符**宽松拆分的列表（逗号 / 空格 / 换行 / 中文逗号顿号）。"""
        value, found = self.lookup(path)
        if not found or value is None:
            return [str(x) for x in default]
        if isinstance(value, str):
            raw_parts: Iterable[str] = _split_loose(value)
        elif isinstance(value, Sequence):
            raw_parts = [str(x) for x in value]
        else:
            self._warn(f"配置项 {path} 不是合法列表（{type(value).__name__}），已回退默认值")
            return [str(x) for x in default]
        out: list[str] = []
        for part in raw_parts:
            token = part.strip()
            if token and token not in out:
                out.append(token)
        return out

    def get_int_list(self, path: str, default: Sequence[int] = ()) -> list[int]:
        """按宽松分隔拆分的整数列表（例如禁言时长序列 ``60,300,1800``）。"""
        out: list[int] = []
        for token in self.get_items(path):
            try:
                out.append(int(token))
            except (TypeError, ValueError):
                self._warn(f"配置项 {path} 含非法整数项，已忽略")
        return out if out else [int(x) for x in default]

    # -- 调试 ---------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """返回原始字典的浅拷贝（供诊断用，注意可能含敏感值）。"""
        return dict(self._values)


def _split_loose(text: str) -> list[str]:
    """按任意常见分隔符拆分，连续分隔符视为一个。"""
    parts: list[str] = []
    buffer: list[str] = []
    for char in text:
        if char in _LOOSE_SEPARATORS:
            if buffer:
                parts.append("".join(buffer))
                buffer = []
        else:
            buffer.append(char)
    if buffer:
        parts.append("".join(buffer))
    return parts
