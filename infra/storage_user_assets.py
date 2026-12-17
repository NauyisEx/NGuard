"""用户文本资产（``user_assets`` 表）—— 目前只放「繁简补充表」（v0.69.0）。

为什么进 DB
-----------
历史上用户的繁简补充表放在 ``<plugin>/data/zh_variants.txt``（文本文件）。它有两个问题：

1. **升级会丢**：插件目录被整目录替换时一起没了（和 ``n_guard.db`` 同样的坑）；
2. **面板没有入口**：用户得自己找到插件目录、用文本编辑器建文件 —— 实际上没人知道。

v0.69.0 起：文件内容一次性导入本表（``key="zh_variants"``），之后唯一数据源是 DB，
面板设置页直接编辑；运行库整体放到 ``<AstrBot>/data/plugin_data/...``，升级不丢。

表结构
------
``key`` 主键、``value`` 原始文本（不解析 —— 解析/校验在 features 层做，便于面板回显
原始内容并逐行报错）、``updated_at`` 更新时间。

设计取舍：存**原始文本**而不是解析后的 dict，原因是"用户输入有错时要能原样回显 +
指出第几行错"；解析失败不能把原文弄丢。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.log import get_logger

_log = get_logger()

#: 繁简补充表的资产键（与迁移来源文件名一致）。
ASSET_ZH_VARIANTS = "zh_variants"


class UserAssetMixin:
    """``user_assets`` 表的读写（主键是资产键）。"""

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # -- 读 ---------------------------------------------------------------

    async def get_user_asset(self, key: str) -> str | None:
        """读一个用户资产；不存在/读失败返回 ``None``（调用方按"未设置"处理）。"""
        name = str(key or "").strip()
        if not name or not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._get_user_asset, name)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取用户资产 %s 失败：%s", name, exc)
            return None

    def _get_user_asset(self, key: str) -> str | None:
        assert self._conn is not None
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM user_assets WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else str(row[0])

    async def list_user_assets(self) -> dict[str, str]:
        """列出全部用户资产 ``{key: value}``；失败返回空字典。"""
        if not self.ready:
            return {}
        try:
            return await asyncio.to_thread(self._list_user_assets)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 列出用户资产失败：%s", exc)
            return {}

    def _list_user_assets(self) -> dict[str, str]:
        assert self._conn is not None
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM user_assets").fetchall()
        return {str(k): str(v) for k, v in rows}

    # -- 写 ---------------------------------------------------------------

    async def save_user_asset(self, key: str, value: str) -> bool:
        """写入/覆盖一个用户资产；成功返回 ``True``（失败只告警，不抛）。"""
        name = str(key or "").strip()
        if not name or not self.ready:
            return False
        try:
            await asyncio.to_thread(self._save_user_asset, name, str(value))
            return True
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 写入用户资产 %s 失败：%s", name, exc)
            return False

    def _save_user_asset(self, key: str, value: str) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_assets (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (key, value, time.time()),
            )
            self._conn.commit()


__all__ = ["ASSET_ZH_VARIANTS", "UserAssetMixin"]
