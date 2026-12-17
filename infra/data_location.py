"""数据目录解析 + 一次性外置迁移（v0.69.0）。

为什么需要它
------------
历史上运行库 ``n_guard.db`` 放在**插件目录内**（``<plugin>/data/``），而
AstrBot 的"上传 zip 安装 / 更新插件"是**整目录替换** —— 一升级就把库删了，
用户只能手工备份/回填，且 Windows/Linux 各写一套脚本。

v0.69.0 起把持久数据放到 AstrBot 官方要求的
``<AstrBot>/data/plugin_data/<插件名>/``（见 AstrBot ``astrbot_path.get_astrbot_plugin_data_path``），
这个目录**不会被插件的安装/更新/卸载默认操作删除**（只有勾选"删除数据"才删）。

本模块只做三件纯函数式的事（不 import astrbot，便于单测）：

1. :func:`resolve_data_dir`：按优先级选目录（env > AstrBot plugin_data > 旧插件目录）；
2. :func:`migrate_data_dir`：首次把旧目录里的运行文件**复制**到新目录（不删旧文件），
   复制后用只读 SQLite ``quick_check`` 校验；校验失败就把副本删掉并回退；
3. :func:`ensure_data_dir`：组合上面两步，返回 ``(最终目录, 迁移报告)``。

安全边界
--------
* **只复制、不移动、不删除**旧文件 —— 升级失败/回滚都还有原库；
* 只复制运行文件（``n_guard.db`` 三件套 + ``zh_variants.txt`` + 其它非 ``.bak-*`` 普通文件），
  **跳过**用户手工放的 ``n_guard.db.bak-*`` 大备份（日志里列出，留给用户自己处理）；
* 校验：只读打开 + ``PRAGMA quick_check``，失败即回退旧目录（插件照常启动，不阻塞）。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from core.log import get_logger

_log = get_logger()

#: plugin_data 下的子目录名（= AstrBot 插件名）。
PLUGIN_DATA_DIR_NAME = "astrbot_plugin_n_guard"

#: 运行库文件名（主库 + WAL 三件套）。
DB_FILENAMES = ("n_guard.db", "n_guard.db-wal", "n_guard.db-shm")


def resolve_data_dir(
    *,
    plugin_dir: Path,
    astrbot_plugin_data_path: str | os.PathLike[str] | None = None,
    env_value: str | None = None,
) -> Path:
    """按优先级决定数据目录（纯函数，不创建目录、不复制）。

    Args:
        plugin_dir: 旧布局的数据目录（``<plugin>/data``）。
        astrbot_plugin_data_path: AstrBot 的 ``data/plugin_data`` 路径；为 ``None``
            表示当前运行环境没有该 API（脱离 AstrBot/单测/旧框架）。
        env_value: ``N_GUARD_DATA_DIR`` 环境变量值（最高优先级，便于运维/测试）。

    Returns:
        选定的数据目录（可能尚不存在）。
    """
    if env_value is not None and str(env_value).strip():
        return Path(str(env_value).strip()).expanduser()
    if astrbot_plugin_data_path:
        return Path(str(astrbot_plugin_data_path)) / PLUGIN_DATA_DIR_NAME
    return Path(plugin_dir)


def _db_is_readable(db_path: Path) -> tuple[bool, str]:
    """只读打开 SQLite 并跑 ``quick_check``。返回 ``(是否可读, 说明)``。"""
    if not db_path.is_file() or db_path.stat().st_size <= 0:
        return False, "文件不存在或为空"
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("PRAGMA quick_check").fetchone()
            result = str((row or ("",))[0])
            return (result.lower() == "ok"), ("" if result.lower() == "ok" else result[:120])
        finally:
            con.close()
    except sqlite3.Error as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _copy_iter(old_dir: Path) -> tuple[list[Path], list[Path]]:
    """列出要复制 / 要跳过的文件。跳过用户手工的 ``.bak-*`` 大备份。"""
    copy: list[Path] = []
    skipped: list[Path] = []
    for path in sorted(old_dir.iterdir()):
        if not path.is_file():
            continue
        name = path.name
        if name.startswith("n_guard.db.bak-") or name.endswith(".bak"):
            skipped.append(path)
            continue
        if name.startswith("."):
            continue
        copy.append(path)
    return copy, skipped


def migrate_data_dir(old_dir: Path, new_dir: Path) -> dict[str, Any]:
    """把旧目录的运行文件复制到新目录（幂等、只复制不删）。

    Args:
        old_dir: 旧数据目录（插件目录内）；不存在或没有主库时直接跳过。
        new_dir: 新数据目录；已有主库时视为"已迁移过"，直接跳过。

    Returns:
        报告字典：``{migrated, reason, copied, skipped_backups, verified, error}``。
    """
    report: dict[str, Any] = {
        "migrated": False,
        "reason": "",
        "copied": [],
        "skipped_backups": [],
        "verified": False,
        "error": "",
    }
    try:
        old_dir = Path(old_dir)
        new_dir = Path(new_dir)
        if old_dir.resolve() == new_dir.resolve():
            report["reason"] = "same_dir"
            return report
        old_db = old_dir / DB_FILENAMES[0]
        if not old_db.is_file() or old_db.stat().st_size <= 0:
            report["reason"] = "no_old_db"
            legacy_assets = old_dir / "zh_variants.txt"
            target_asset = new_dir / legacy_assets.name
            if legacy_assets.is_file() and not target_asset.exists():
                try:
                    new_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(legacy_assets, target_asset)
                    report["copied"] = [legacy_assets.name]
                except OSError as exc:
                    report["reason"] = f"copy_failed:{legacy_assets.name}"
                    report["error"] = f"{type(exc).__name__}: {exc}"
            return report
        if (new_dir / DB_FILENAMES[0]).is_file():
            report["reason"] = "new_db_exists"
            return report

        new_dir.mkdir(parents=True, exist_ok=True)
        files, skipped = _copy_iter(old_dir)
        report["skipped_backups"] = [p.name for p in skipped]
        copied: list[Path] = []
        for path in files:
            target = new_dir / path.name
            try:
                shutil.copy2(path, target)
                copied.append(target)
            except OSError as exc:
                report["reason"] = f"copy_failed:{path.name}"
                report["error"] = f"{type(exc).__name__}: {exc}"
                for item in copied:
                    try:
                        item.unlink()
                    except OSError:
                        pass
                return report
        report["copied"] = [p.name for p in copied]
        ok, why = _db_is_readable(new_dir / DB_FILENAMES[0])
        if not ok:
            #: 校验失败：删掉这次的副本，调用方回退旧目录（旧库本身可能已坏）。
            for item in copied:
                try:
                    item.unlink()
                except OSError:
                    pass
            report["reason"] = "verify_failed"
            report["error"] = why
            return report
        report["migrated"] = True
        report["verified"] = True
        report["reason"] = "copied"
        _log.info(
            "[N-Guard] 数据目录外置：已把 %d 个运行文件复制到 %s（旧目录保留：%s）",
            len(report["copied"]),
            new_dir,
            old_dir,
        )
        if report["skipped_backups"]:
            _log.info(
                "[N-Guard] 旧目录里的手工 DB 备份未复制（%d 个）——如仍需要请自行移动：%s",
                len(report["skipped_backups"]),
                ", ".join(report["skipped_backups"][:5]),
            )
        return report
    except Exception as exc:  # noqa: BLE001 - 迁移失败绝不能拖垮插件启动
        report["reason"] = "exception"
        report["error"] = f"{type(exc).__name__}: {exc}"
        return report


def ensure_data_dir(
    *,
    plugin_dir: Path,
    astrbot_plugin_data_path: str | os.PathLike[str] | None = None,
    env_value: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """选目录并在需要时做一次性外置迁移。

    Returns:
        ``(最终使用的数据目录, 报告)``。迁移失败时**回退旧目录**，插件照常启动。
    """
    old_dir = Path(plugin_dir)
    chosen = resolve_data_dir(
        plugin_dir=old_dir,
        astrbot_plugin_data_path=astrbot_plugin_data_path,
        env_value=env_value,
    )
    if chosen.resolve() == old_dir.resolve():
        return chosen, {"migrated": False, "reason": "legacy_plugin_dir",
                        "copied": [], "skipped_backups": [], "verified": False,
                        "error": ""}
    report = migrate_data_dir(old_dir, chosen)
    if report.get("migrated") or report.get("reason") in ("no_old_db", "new_db_exists", "same_dir"):
        return chosen, report
    #: 复制失败 / 校验失败时继续使用旧目录，并把原因交给调用方打日志。
    return old_dir, report


__all__ = [
    "DB_FILENAMES",
    "PLUGIN_DATA_DIR_NAME",
    "ensure_data_dir",
    "migrate_data_dir",
    "resolve_data_dir",
]
