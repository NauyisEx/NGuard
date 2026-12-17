"""插件设置的持久化（``plugin_settings`` 表）—— **配置不再只活在 AstrBot 那页**。

为什么需要它
------------
用户的话（提了三次）：

> 「所有的设置都应该改到 Web 管理面板来，都说了原先那个 AstrBot 自带的设置面板不好用。」
> 「这个邮件管理面板为什么没有 SMTP 服务器设置？」

AstrBot 的插件配置页只能渲染 `_conf_schema.json` 定义的那一长列，**没法分标签、
没法按主题折叠、没法做"下拉选已有模型"这种控件**。要做出好用的设置界面，
配置就得存在我们自己的库里，由面板直接读写。

数据形态
--------
一行一个键，键就是 schema 的键（**点分路径**，例如 ``advanced.image_max_mb``）。
存点分路径而不是嵌套结构，是因为：

* 面板提交的就是"某个键改成了某个值"，按行更新最简单；
* 不用为了改一个深层键去重写整棵嵌套字典（那正是旧项目"改 A 坏 B"的来源）。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()

#: 设置版本键（供上层判断是否需要重建缓存）。
KV_SETTINGS_VERSION = "settings_version"


class PluginSettingsMixin:
    """``plugin_settings`` 表的读写。主键是键名（点分路径）。"""

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # -- 读 ---------------------------------------------------------------

    async def load_settings(self) -> dict[str, Any]:
        """读出全部设置。``{点分键: 值}``；读失败返回空字典（调用方退回 schema 默认）。"""
        if not self.ready:
            return {}
        try:
            return await asyncio.to_thread(self._load_settings)
        except Exception as exc:
            _log.warning("[N-Guard] 读取插件设置失败（将退回默认值）：%s", exc)
            return {}

    def _load_settings(self) -> dict[str, Any]:
        assert self._conn is not None
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM plugin_settings").fetchall()
        out: dict[str, Any] = {}
        for key, raw in rows:
            try:
                out[str(key)] = json.loads(raw)
            except Exception:
                # 手改过库、或旧版本写进去的非 JSON —— 跳过并留痕，不静默
                _log.warning("[N-Guard] 设置项 %s 的值不是合法 JSON，已跳过", key)
        return out

    async def count_settings(self) -> int:
        """已保存的设置条数（0 表示还没迁移过）。"""
        if not self.ready:
            return 0
        try:
            return int(await asyncio.to_thread(self._count_settings))
        except Exception:
            return 0

    def _count_settings(self) -> int:
        assert self._conn is not None
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM plugin_settings").fetchone()[0])

    # -- 写 ---------------------------------------------------------------

    async def save_settings(self, values: Mapping[str, Any]) -> int:
        """**批量**保存设置（一次事务）。返回真正写入的条数。

        只写调用方给的键 —— 面板每次提交的都是"这一页上的全部字段"，
        所以等价于覆盖式保存。
        """
        if not self.ready or not values:
            return 0
        payload: list[tuple[str, str]] = []
        for key, value in values.items():
            name = str(key or "").strip()
            if not name:
                continue
            try:
                payload.append((name, json.dumps(value, ensure_ascii=False)))
            except (TypeError, ValueError):
                _log.warning("[N-Guard] 设置项 %s 的值无法序列化，已跳过", name)
        if not payload:
            return 0
        try:
            return await asyncio.to_thread(self._save_settings, payload)
        except Exception as exc:
            _log.warning("[N-Guard] 写入插件设置失败：%s", exc)
            return 0

    def _save_settings(self, payload: list[tuple[str, str]]) -> int:
        assert self._conn is not None
        now = time.time()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO plugin_settings (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                [(key, value, now) for key, value in payload],
            )
            self._bump_kv(self._conn, KV_SETTINGS_VERSION)
            self._conn.commit()
        return len(payload)


__all__ = ["KV_SETTINGS_VERSION", "PluginSettingsMixin"]
