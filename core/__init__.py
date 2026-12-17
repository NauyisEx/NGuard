"""N-Guard 领域层。

本包（`core/`）以及其下的 `rules/`、`actions/` 属于**纯领域层**，硬约束：

    不得 import astrbot / botpy / 任何平台 SDK。

理由有两条，缺一不可：

1. **可移植**：换平台或增加平台时，业务逻辑一行不改。领域层只认
   `core.ports` 里的抽象接口，具体实现在 `adapters/` 与 `infra/`。
2. **可测试**：单元测试可以脱离 AstrBot 直接跑，不需要真起一个机器人进程。
   这是本项目最重要的工程约束之一 —— 旧项目最大的教训就是业务逻辑与
   平台 SDK 缠在一起，导致既测不了也改不动。

版本号三处同步之一（另两处：`metadata.yaml` 的 `version`、`main.py` 的 `PLUGIN_VERSION`）。
"""

__version__ = "v0.1.0"
