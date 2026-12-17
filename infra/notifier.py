"""邮件通知实现（SMTP）。

设计约束（每一条都对应一个现实故障）

1. **发送失败绝不能影响审核主流程**。SMTP 是整个插件里最容易超时的一环，
   把它做成阻断式会让流水线卡在"撤回成功了但通知卡住了"的状态。
2. **配置每次现读**。运营在面板上改完 SMTP 就应当立即生效，
   而不是等重启 —— 旧项目就有过"改了配置要重启才生效"的坑。
3. **收件人为空时返回 skipped 而不是 failed**。这两种情况对运营的含义
   完全不同：一个是"我还没配"，一个是"我配了但发不出去"。
4. **正文不打印收件人**。邮件正文可能被转发，收件人属于配置敏感信息。
"""

from __future__ import annotations

import asyncio
import smtplib
from email import encoders as _email_encoders
from email.header import Header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any, Sequence

from core import keys
from core.log import get_logger

#: 关闭连接（``QUIT``）最多等多久。**独立于**发信超时 —— 见 :func:`_quit_quietly`。
_QUIT_TIMEOUT_SECONDS = 2.0

#: 未显式传超时时的兜底（正常路径由配置 ``advanced.notify_smtp_timeout`` 传入）。
#: ⚠️ 旧实现把它**写死**在 ``smtplib.SMTP(...)`` 里，导致面板上那个
#: 「SMTP 发送超时」改了完全没用（用户从 10 调到 30 仍每次超时）。
_DEFAULT_SOCKET_TIMEOUT = 15.0
from core.models import (
    CODE_DISABLED,
    CODE_FAILED,
    CODE_SKIPPED,
    CODE_TIMEOUT,
    ActionResult,
)
from core.ports import MailAttachment

#: SMTP 的**失败归因与措辞**从本模块拆出（见 `infra/smtp_diag.py` 的模块说明）：
#: `notifier.py` 已到 400 行预算，而"怎么发"与"发不出去时怎么说"本来就是两件事。
#: 旧名字**照旧从这个模块可用**（再导出）—— 调用方与既有测试一行都不用改。
from .smtp_diag import (  # noqa: E402
    SmtpSendTimeout,
    code_hint as _smtp_hint,
    failure_reason as _smtp_failure_reason,
    interrupt_detail as _interrupt_detail,
    timeout_detail as _timeout_detail,
)

_log = get_logger()

#: base64 编码（邮件附件的标准做法）。单独取个别名，避免到处 import encoders。
_encode_base64 = _email_encoders.encode_base64


class SmtpNotifier:
    """SMTP 邮件通知器。实现 :class:`core.ports.NotifierPort`。"""

    def __init__(self, settings: Any = None) -> None:
        self._settings = settings

    def bind(self, settings: Any) -> None:
        """重新绑定配置（面板保存后调用，无需重启）。"""
        self._settings = settings

    async def send_mail(
        self,
        *,
        subject: str,
        body: str,
        to: str = "",
        attachments: Sequence[MailAttachment] = (),
        force: bool = False,
    ) -> ActionResult:
        settings = self._settings
        if settings is None:
            return ActionResult.failure("notify", CODE_SKIPPED, "配置不可用")

        # ``force=True`` 时跳过总开关：模型运维告警有自己的开关
        # （``advanced.judge_alert_enable``），不该被"违规邮件"的总开关连带关掉。
        # 见 core.ports.NotifierPort.send_mail 的说明。
        if not force and not settings.get_bool(keys.NOTIFY_EMAIL_ENABLE, False):
            return ActionResult.failure("notify", CODE_DISABLED, "邮件通知未启用")

        host = settings.get_str(keys.NOTIFY_SMTP_HOST, "").strip()
        if not host:
            return ActionResult.failure("notify", CODE_SKIPPED, "未配置 SMTP 服务器")

        # 收件人**按群配置**：调用方（NotifyAction）从本群策略里取出后传进来。
        # 只有它没给的时候才回落到全局收件人（兼容旧的直连调用与单测）。
        recipients = _split_recipients(to or settings.get_str(keys.NOTIFY_EMAIL_TO, ""))
        if not recipients:
            return ActionResult.failure("notify", CODE_SKIPPED, "未配置收件人")

        port = settings.get_int(keys.NOTIFY_SMTP_PORT, 465, minimum=1, maximum=65535)
        user = settings.get_str(keys.NOTIFY_SMTP_USER, "").strip()
        password = settings.get_str(keys.NOTIFY_SMTP_PASSWORD, "")
        use_tls = settings.get_bool(keys.NOTIFY_SMTP_TLS, True)
        sender = settings.get_str(keys.NOTIFY_MAIL_FROM, "").strip() or user
        timeout = settings.get_float(
            keys.ADV_NOTIFY_SMTP_TIMEOUT, 10.0, minimum=1.0)

        # 附件总量在这里**再兜一次底**：动作层已经按配置挑过，
        # 但端口可能被别的调用方直接用（面板测试发信、未来的其它通道），
        # 而"附件过大 → SMTP 超时"在运维眼里就是"通知发不出去"。
        max_bytes = settings.get_int(
            keys.ADV_NOTIFY_ATTACH_MAX_MB, 10, minimum=1) * 1024 * 1024
        kept, dropped = _fit_attachments(attachments, max_bytes)

        try:
            message = _build_message(sender, recipients, subject, body, kept)
        except Exception as exc:
            return ActionResult.failure("notify", CODE_FAILED, f"构造邮件失败：{type(exc).__name__}")

        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    _send_sync, host, port, user, password, use_tls,
                    sender, recipients, message, timeout,
                ),
                timeout=timeout + 2.0,
            )
        except SmtpSendTimeout as exc:
            #: 内层 socket 超时。**它必须与下面的"外层等待超时"分开**（2026-10-07）：
            #: Python 3.11+ 里 ``socket.timeout`` 与 ``asyncio.TimeoutError``
            #: **是同一个类**（``TimeoutError``），所以原先两种超时在 except 里
            #: 完全分不开 —— 而它们的含义差得很远：
            #:   · 内层 = 服务器**没在预期时间内回话**（信可能已经收下）
            #:   · 外层 = 我们的看门狗到点了（线程**还在跑**，信可能稍后才发出）
            #: 所以这里用一个**自己定义的、不继承 TimeoutError 的**异常来区分。
            return ActionResult.failure(
                "notify", CODE_TIMEOUT,
                _interrupt_detail(exc.phase, exc.how, timeout),
            )
        except asyncio.TimeoutError:
            #: 外层兜底：`to_thread` **无法被取消** —— 线程仍在发送，
            #: 所以这封信**可能随后就发出去了**。措辞必须如实（见 interrupt_detail）。
            return ActionResult.failure(
                "notify", CODE_TIMEOUT,
                _interrupt_detail("sendmail", "timeout", timeout),
            )
        except Exception as exc:
            #: ⚠️ 这里**原先只记异常类型名**（`SMTPAuthenticationError`），
            #: 于是 2026-10-07 用户报「总是显示发送失败」时**无从下手**：
            #: 那一个类型名把下面几种**下一步完全不同**的情况压成了同一句话 ——
            #:   · ``534`` 需要「App 专用密码 / 授权码」（还在用登录密码）
            #:   · ``535`` 账号或口令被拒（口令失效 / 账号归属不对）
            #:   · ``550/553`` 发件人地址不被该服务商允许
            #: 服务端的**回复码与说明**才是唯一能定位的证据，必须留下来。
            #:
            #: 关于"不记正文"那条老注释：SMTP 异常的 ``args`` 里是**服务端的
            #: 回复文本**（状态码 + 英文说明），**不含**邮件正文；而邮件正文
            #: 是我们自己构造的，与这个异常无关。为万无一失，下面仍会把口令
            #: 原文抹掉再输出（服务端理论上不该回显口令，但成本为零）。
            reason = _smtp_failure_reason(exc, password)
            _log.warning("[N-Guard] 邮件通知发送失败：%s", reason)
            return ActionResult.failure("notify", CODE_FAILED, reason)

        detail = f"已发送至 {len(recipients)} 个收件人"
        if kept:
            detail += f"，附 {len(kept)} 张图"
        if dropped:
            # 被丢弃的附件必须**说出来** —— 否则管理员会以为"没图就是没图"
            detail += f"（{dropped} 张因超出附件上限未附）"
            _log.info("[N-Guard] 告警邮件有 %d 张图因超出附件上限未附", dropped)
        return ActionResult.success("notify", detail)


def _split_recipients(raw: str) -> list[str]:
    if not isinstance(raw, str):
        return []
    out: list[str] = []
    for token in raw.replace(";", ",").replace("\n", ",").split(","):
        address = token.strip()
        if address and "@" in address and address not in out:
            out.append(address)
    return out


def _fit_attachments(
    attachments: Sequence[MailAttachment], max_bytes: int
) -> tuple[list[MailAttachment], int]:
    """按总大小上限挑附件，返回 ``(保留的, 被丢掉的张数)``。

    **按顺序保留**（先到先得），而不是"挑最小的" —— 顺序与消息里的图片顺序一致，
    管理员看邮件时能对上"第几张"。丢弃数量要报出去，让调用方写进结果明细。
    """
    kept: list[MailAttachment] = []
    total = 0
    dropped = 0
    for item in attachments or ():
        size = item.size()
        if size <= 0:
            dropped += 1
            continue
        if total + size > max_bytes:
            dropped += 1
            continue
        kept.append(item)
        total += size
    return kept, dropped


def _build_message(
    sender: str,
    recipients: list[str],
    subject: str,
    body: str,
    attachments: Sequence[MailAttachment] = (),
) -> MIMEText | MIMEMultipart:
    """构造邮件。**没有附件时仍返回 MIMEText** —— 保持与旧行为逐字一致。"""
    if not attachments:
        message: MIMEText | MIMEMultipart = MIMEText(body, "plain", "utf-8")
    else:
        message = MIMEMultipart()
        message.attach(MIMEText(body, "plain", "utf-8"))
        for item in attachments:
            maintype, _, subtype = str(item.mime or "").partition("/")
            if not subtype:
                maintype, subtype = "application", "octet-stream"
            part = MIMEBase(maintype, subtype)
            part.set_payload(item.data)
            _encode_base64(part)
            # 文件名用 RFC2231 编码，中文名才不会在客户端变成乱码
            part.add_header(
                "Content-Disposition",
                "attachment",
                filename=("utf-8", "", str(item.filename or "attachment")),
            )
            message.attach(part)
    message["Subject"] = Header(subject or "N-Guard 告警", "utf-8")
    message["From"] = formataddr((str(Header("N-Guard", "utf-8")), sender))
    message["To"] = ", ".join(recipients)
    return message


def _send_sync(
    host: str,
    port: int,
    user: str,
    password: str,
    use_tls: bool,
    sender: str,
    recipients: list[str],
    message: MIMEText,
    timeout: float = _DEFAULT_SOCKET_TIMEOUT,
) -> None:
    """真正发信。**异常只表示"服务器没能在预期时间内把这封信收下"**。

    ⚠️ 三条纪律（2026-10-07 用户报「总是显示发送超时，但邮件照样收到」后定下）：

    1. **socket 超时必须来自配置**。旧实现把 ``timeout=15`` 写死在
       ``smtplib.SMTP(...)`` 里，于是面板上那个「SMTP 发送超时」**改了完全没用**
       —— 用户从 10 秒一路调到 30 秒，仍然每次都超时。
       这正是本项目最忌讳的「配置看着生效、实际没有」。
    2. **``QUIT`` 不得影响结果**（见 :func:`_quit_quietly`）。
    3. **超时要说出"卡在哪一步"**（``phase``）—— 只有这样才能回答
       "这封信到底有没有可能已经发出去了"，而这决定了用户能不能安全重试。
    """
    try:
        if port == 465:
            client = smtplib.SMTP_SSL(host, port, timeout=timeout)
        else:
            client = smtplib.SMTP(host, port, timeout=timeout)
    except TimeoutError as exc:
        #: 连都连不上 ⇒ 这封信**可以肯定没发出去**。
        raise SmtpSendTimeout("connect") from exc

    phase = "starttls"
    try:
        if port != 465 and use_tls:
            client.starttls()
        phase = "login"
        if user:
            client.login(user, password)
        #: ``sendmail`` 会一直等到 DATA 结束后的 ``250``。
        #: ⚠️ 就在这一步，**信的内容已经全部发给了服务器** ——
        #: 所以这里超时时，信可能已经被收下（这正是用户遇到的情况）。
        phase = "sendmail"
        client.sendmail(sender, recipients, message.as_string())
    except TimeoutError as exc:
        #: 只把**超时**转成可区分的类型；其它异常（认证失败、连接被拒…）
        #: 原样往上抛 —— 它们各自有不同的下一步，不该被归到"超时"里去糊掉。
        raise SmtpSendTimeout(phase, "timeout") from exc
    except smtplib.SMTPServerDisconnected as exc:
        #: ⚠️ 这一条是写端到端测试时才发现的（2026-10-07）：
        #: ``smtplib.SMTP.sendmail`` 会把 ``OSError`` **统一转成**
        #: ``SMTPServerDisconnected``，而 ``socket.timeout`` 正是 ``OSError`` 的子类
        #: ⇒ **"等服务器确认等到超时"到了外面长得像"连接被断开"**。
        #: 若只认 ``TimeoutError``，真实场景里最常见的那一类就会漏掉，
        #: 用户拿到的又是不带 phase 的原始异常名。
        #:
        #: 只有在 **sendmail 阶段**才这样归类：那时 DATA 已经发出去，
        #: 结果**不确定**（可能已投递），必须按"可能已经发出"如实说。
        #: 连接/登录阶段掉线则原样抛出 —— 那不是"可能已发出"，
        #: 而且它多半不是超时，套上"超时"的措辞反而是误导。
        if phase == "sendmail":
            raise SmtpSendTimeout(phase, "disconnected") from exc
        raise
    finally:
        #: 无论成功失败都道个别；但**它的成败与耗时都不参与结果判定**。
        _quit_quietly(client)


def _quit_quietly(client: Any, timeout: float = _QUIT_TIMEOUT_SECONDS) -> None:
    """礼貌道别（``QUIT``）。**绝不影响发送结果，也绝不长时间阻塞。**

    三条理由：

    * ``sendmail()`` 一返回就说明服务器**已经收下**这封信（DATA 后的 ``250``
      已经收到）⇒ 之后无论 ``QUIT`` 成不成，信都已经发出去了；
    * 但 ``QUIT`` 要等服务器的 ``221``，而服务器可能很慢 —— 旧实现就让它用
      **15 秒**的 socket 超时去干等，最坏白白吃掉 15 秒预算，
      把一次**成功**的发送拖成外层超时；
    * 所以这里给一个**独立的短超时**，失败就 ``close()`` 收场，异常一律吞掉。
    """
    try:
        sock = getattr(client, "sock", None)
        if sock is not None:
            sock.settimeout(max(0.5, float(timeout)))
        client.quit()
    except Exception:                            # noqa: BLE001
        #: QUIT 只是礼貌：服务器已经收下信件，这里失败**不该**影响结果。
        try:
            client.close()
        except Exception:                        # noqa: BLE001
            pass

