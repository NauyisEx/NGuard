"""平台适配层。

当前实现 QQ 开放平台的 WebSocket（``qq_official``）和 Webhook
（``qq_official_webhook``）适配。该层是**唯一**允许 import
AstrBot / botpy 等平台 SDK 的地方，它把平台事件翻译成 ``core`` 的
``RawInbound``，并把 ``core`` 的抽象调用翻译成具体的平台 API。

新增平台 = 在本目录加一个实现 ``core.ports.PlatformPort`` 的类，
领域层一行不改。
"""
