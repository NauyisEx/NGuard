"""统一日志入口（只依赖标准库）。

为什么 logger 名必须是 `astrbot.plugin.<插件目录名>`：

    AstrBot 在每次插件 ``load()`` 的末尾会**无条件清空 root 的全部 logging handler**。
    若插件使用自己造的普通 logger 名，运行期日志会被整条丢弃（只剩 stderr），
    表现为「面板上做的操作，日志里查无此事」——这是旧项目踩过并留档的坑。

    使用框架托管名后，运行期日志才会被框架接管并落盘。

本模块刻意不 import 任何 AstrBot 模块，因此领域层可以放心使用，
既保持「零平台依赖」，又不丢日志。
"""

from __future__ import annotations

import logging
import os

#: 框架托管 logger 名。与插件目录名一致。
DEFAULT_LOGGER_NAME = "astrbot.plugin.astrbot_plugin_n_guard"

_logger_name = os.environ.get("N_GUARD_LOGGER_NAME") or DEFAULT_LOGGER_NAME


def set_logger_name(name: str) -> None:
    """覆盖 logger 名。默认已正确，一般无需调用；主要供测试与装配层使用。"""
    global _logger_name
    if isinstance(name, str) and name.strip():
        _logger_name = name.strip()


def logger_name() -> str:
    """返回当前生效的 logger 名（便于测试断言）。"""
    return _logger_name


def get_logger() -> logging.Logger:
    """取得插件统一 logger。

    不做任何 handler 配置 —— handler 由 AstrBot 框架负责安装。
    """
    return logging.getLogger(_logger_name)
