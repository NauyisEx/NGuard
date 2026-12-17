"""SMTP 的**失败归因与措辞** —— 纯函数，不做任何网络 IO。

从 :mod:`infra.notifier` 拆出。拆的理由有两条，都不是"文件太长"而已：

1. **`infra/notifier.py` 已到 407 行，越过本项目的 400 行预算**。
   项目纪律是「逻辑膨胀要拆文件，**不抬预算**」。
2. **职责本来就不同**：notifier 负责"怎么把信发出去"（连服务器、登录、DATA、
   道别）；本模块负责"发不出去时**怎么跟人说**"（归因 + 下一步）。
   后者不碰 socket，因此可以**完全脱离网络单测**。

### 本模块存在的根本原因（2026-10-07）

一天之内，同一类缺陷在 SMTP 这条链上暴露了两次，都是"信息不足导致用户查不出原因"：

* **12:01**：日志只有 ``SMTPAuthenticationError`` —— 一个类型名把
  ``534``（要应用专用密码）/ ``535``（口令被拒）/ ``550``（发件人不允许）
  压成同一句话，而它们的**下一步完全不同**（用户因此来问"苹果是不是要 SSL"）。
* **12:44**：用户报「总是显示发送超时，但邮件照样收到」。
  根因是 ``socket.timeout`` 与 ``asyncio.TimeoutError`` 在 3.11+ **是同一个类**，
  于是"服务器没回话"被当成"我们等超时了"，两种含义天差地别的超时被合并成
  ``SMTP 发送超时``。

⇒ 本模块把两件事分开：
* :class:`SmtpSendTimeout` —— **刻意不继承** ``TimeoutError``，让"内层 socket 超时"
  与"外层看门狗超时"在 ``except`` 里分得开；
* :func:`timeout_detail` —— 按"信**有没有可能已经发出去**"分两档措辞。
  发信不幂等：报错了用户就会再点一次，**重复投递**比"报模糊的错"更糟。
"""

from __future__ import annotations

__all__ = [
    "SmtpSendInterrupted",
    "SmtpSendTimeout",
    "code_hint",
    "failure_reason",
    "interrupt_detail",
    "timeout_detail",
]


class SmtpSendInterrupted(Exception):
    """发信过程**被中断**，并记下"怎么断的"与"卡在哪一步"。

    * ``phase``：``connect`` / ``starttls`` / ``login`` / ``sendmail``
    * ``how``  ：``timeout``（超时）或 ``disconnected``（连接被断开）

    ⚠️ **为什么把"断开"也算进来**（2026-10-07 写端到端测试时才发现的）：
    ``smtplib.SMTP.sendmail`` 内部会把 ``OSError`` **统一转成**
    ``SMTPServerDisconnected`` —— 而 ``socket.timeout`` 正是 ``OSError`` 的子类。
    所以"等服务器确认等到超时"这件事，到了外面**长得像"连接被断开"**。
    只按 ``TimeoutError`` 判断就会漏掉这类（真实场景里最常见的那一类）。

    ⚠️ 刻意**不继承** ``TimeoutError``：Python 3.11+ 里
    ``socket.timeout`` 就是 ``TimeoutError``，而 ``asyncio.TimeoutError``
    **也是** ``TimeoutError`` —— 三者同一个类。若继承了它，
    调用点的 ``except asyncio.TimeoutError`` 又会把内层中断一并接走，
    我们就又回到"两种超时分不开"的老问题上。
    """

    def __init__(self, phase: str, how: str = "timeout") -> None:
        self.phase = str(phase or "unknown")
        self.how = str(how or "timeout")
        super().__init__(f"SMTP 发送中断（{self.how}@{self.phase}）")


#: 兼容别名：本类最早只表示"超时"，后来把"断开"也纳入。
#: 保留旧名字，免得已经引用它的测试与调用点失效。
SmtpSendTimeout = SmtpSendInterrupted


def interrupt_detail(phase: str, how: str, timeout: float) -> str:
    """中断了该怎么说 —— **按"信有没有可能已经发出去"分两档**。

    为什么非要分（而不是统一说"发送失败"）：发信**不是幂等**操作。
    如果服务器其实已经收下、我们却只报"失败"，用户会**再点一次** ⇒
    收件人收到两封，而"多发一封含聊天记录的告警"是很尴尬的。
    本项目对撤回超时早就立过同一条规矩（「可能已经撤回、也可能没撤，
    请到群里看一眼再决定」）—— 这里照做。
    """
    seconds = f"{float(timeout):.0f}"
    if phase in ("connect", "starttls", "login"):
        #: 这三个阶段**还没开始发信** ⇒ 可以安全重试。
        what = "超时" if how == "timeout" else "中断"
        return (
            f"SMTP 连接/登录阶段{what}（{seconds} 秒）：**还没开始发信**，可以直接重试。"
            f"请检查网络、服务器地址与端口。"
        )
    #: sendmail 阶段：DATA 已经发出去 ⇒ **不许说"没发出去"**。
    head = (f"SMTP 发送超时（{seconds} 秒）" if how == "timeout"
            else "SMTP 在发信过程中断开")
    return (
        f"{head}：**邮件可能已经发出** —— "
        f"请先到收件箱确认，再决定要不要重发（重发会重复投递）。"
        f"若经常出现，把「SMTP 发送超时」调大（当前 {seconds} 秒）。"
    )


def timeout_detail(phase: str, timeout: float) -> str:
    """兼容旧调用：只关心 ``phase``（视作超时）。"""
    return interrupt_detail(phase, "timeout", timeout)


def failure_reason(exc: BaseException, secret: str = "") -> str:
    """把 SMTP 异常压成**一句话：类型 + 状态码 + 服务端原话 + 下一步**。

    为什么要带上状态码：只给类型名等于让用户去猜，
    而 ``534`` / ``535`` / ``550`` 的**下一步完全不同**。
    """
    code = ""
    chunks: list[str] = []
    for arg in (getattr(exc, "args", ()) or ()):
        #: ⚠️ 状态码**可能是 int，也可能是纯数字字符串** —— 不同 smtplib 调用路径
        #: 与不同服务端的报法不一致。只认 int 会让"能识别的那些"拿到下一步建议、
        #: 而另一批拿不到 —— 于是同一个问题时而说清、时而说不清。
        if not code and isinstance(arg, int):
            code = str(arg)
            continue
        if not code and isinstance(arg, str) and arg.strip().isdigit():
            code = arg.strip()
            continue
        if isinstance(arg, (bytes, bytearray)):
            chunks.append(arg.decode("utf-8", "replace"))
        else:
            chunks.append(str(arg))
    text = " ".join(chunks).strip() or str(exc)
    if secret:
        #: 口令原文一律抹掉再输出（日志与面板都可能被截图/转发）。
        text = text.replace(str(secret), "***")
    text = " ".join(text.split())[:200]
    head = f"{type(exc).__name__}({code})" if code else type(exc).__name__
    hint = code_hint(code)
    return f"{head}：{text}｜{hint}" if hint else f"{head}：{text}"


def code_hint(code: str) -> str:
    """按 SMTP 状态码给出**下一步动作**（只讲通用规则，不编造原因）。

    ⚠️ 未知状态码必须返回空串 —— 编一个"听起来合理"的原因比不说更糟，
    它会把用户引向错误的修改方向。
    """
    if not code:
        return ""
    if code == "534":
        return ("该服务商要求用「应用专用密码 / 授权码」，而不是登录密码"
                "（Gmail、iCloud、QQ 邮箱等都是这样）")
    if code == "535":
        return ("账号或口令被拒：请确认用的是应用专用密码、且未被撤销；"
                "用户名要填**完整邮箱地址**")
    if code in ("550", "553", "554"):
        return "发件人地址不被该服务商允许：请让「发件人」与登录账号一致，或使用已验证的别名"
    if code in ("421", "454"):
        return "服务商临时拒绝（常见于频率限制或 IP 信誉），稍后再试"
    return ""
