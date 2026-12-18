"""统一使用 AstrBot 提供的插件级日志记录器。"""

from __future__ import annotations

from astrbot.api import logger

# AstrBot 为此插件创建的 logger 名称。测试捕获日志时使用同一个名称。
DEFAULT_LOGGER_NAME = "astrbot.plugin.astrbot_plugin_n_guard"


def get_logger():
    """返回 AstrBot 的上下文日志代理。

    该代理会按调用模块解析所属插件，并保留标准 logging 的 `%s` 参数格式。
    日志级别和 handler 均由 AstrBot 管理。
    """
    return logger


def logger_name() -> str:
    """返回 AstrBot 分配给本插件的日志名称，供测试定向捕获。"""
    return DEFAULT_LOGGER_NAME
