"""基础设施层。

放"可以依赖外部世界"的实现：SQLite 持久化、SMTP 邮件、LLM 客户端、日志装配。

与 ``core/`` 的边界：``infra/`` 实现 ``core.ports`` 里定义的抽象接口，
因此它 **可以** import 第三方库，但 ``core/`` **不可以** import 它。
"""
