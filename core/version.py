"""版本号 —— **单一来源**。

为什么单独一个文件
------------------
版本号会被三处看到，它们必须永远一致：

1. AstrBot 插件列表（读 ``metadata.yaml`` 的 ``version``）；
2. 插件日志（启动横幅）；
3. **面板控制台**（用户判断"我这次刷新到底更新了没有"）。

三处各写一份必然漂移，所以只在这里定义，另两处由
``tests/test_version_contract.py`` 断言与这里一致 —— 改了忘同步会当场变红。

版本号规则
----------
``vMAJOR.MINOR.PATCH``（语义化版本的 0.x 阶段，功能还在快速演进）：

* **MINOR**：新增功能 / 行为变更（例如"每群一份配置"这种模型级改动）；
* **PATCH**：只修 bug、不动行为契约；
* 每一个**交付**都要递增并在 ``CHANGELOG.md`` 里留一条 ——
  否则用户没法判断"面板里看到的是新版还是旧版"。

> 这条规矩是用户立的：「为什么你更新的东西不写版本号？那我怎么知道
> 在插件里刷新了到底是更新还是没更新？每次更新都要写版本号，写版本更新说明。」
"""

from __future__ import annotations

import time

#: 当前版本。**改这里之后必须同步** ``metadata.yaml`` 与 ``CHANGELOG.md``。
__version__ = "v0.78.1"

#: 插件被加载的时刻（``main.py`` 在初始化时打点）。
#:
#: 为什么面板需要它：**刷新页面只更新前端，后端仍是旧代码** ——
#: 这是最容易误判的一件事。有了这个时间戳，
#: "后端是什么时候加载的"一眼可见：没重启过就还是旧的。
_loaded_at: float = 0.0


def mark_loaded() -> float:
    """由插件入口在加载/重载时调用。返回本次打点的时间戳。"""
    global _loaded_at
    _loaded_at = time.time()
    return _loaded_at


def loaded_at() -> float:
    """插件加载时刻；还没打点过返回 0。"""
    return _loaded_at


def stamp() -> str:
    """当前本地时间的可读形式（日志与面板展示用）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def describe() -> dict[str, object]:
    """面板要的版本信息（后端侧）。"""
    return {"version": __version__, "loaded_at": _loaded_at}


__all__ = ["__version__", "describe", "loaded_at", "mark_loaded", "stamp"]
