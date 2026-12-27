"""群绑定服务 —— 把"不透明 openid"与"人类认得出的群"对应起来。

解决的问题（冷启动死结）
------------------------
QQ 开放平台只给 ``group_openid``，而且**机器人没收到消息时拿不到任何群标识**。
管理员想给某个群配策略，却没法告诉插件"我要配的是哪个群"。

流程
----
1. 管理员在控制台「群与绑定」页创建绑定（备注 + 自填群号）→ 拿到**绑定码**；
2. 在目标群里用**任意账号**把码发出来；
3. 插件收到码 → 认出这是哪个群 → 写成绑定。

安全设计（逐条对应真实攻击面）
------------------------------
| 威胁 | 对策 |
| :--- | :--- |
| 库泄露后码被复用 | **只存 ``sha256``**，明文从不落库 |
| 猜码 | 12 位 base31 随机（约 **59 bit**），且只有 pending 的码才有效 |
| 重放（两个群同时发同一个码） | **条件更新**（``WHERE status='pending'``）保证一次性 |
| 同一个群绑两遍（发两个不同的码） | **同一条 UPDATE 里的 ``NOT EXISTS``** 保证一个群只有一条生效绑定 |
| 码长期有效被翻旧聊天记录找到 | **有效期**（默认 30 分钟） |
| 暴力枚举 | **按群计失败次数**，超限后一段时间内不再处理码 |
| 凭据意外公开 | 绑定码由控制台生成，再由管理员发到目标群完成绑定 |

⚠️ **真实群号只是标签**
--------------------
用户填的群号**无法验证**，可能填错或故意填别人的。因此它**只用于显示**，
不参与任何身份判断 —— 身份一律用平台给的 ``group_ref``。
界面上要标注为「自填」。
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any, Mapping

from core.log import get_logger
from infra.grouptemplate import apply_template_to_group
from infra.storage_pairings import (
    STATUS_BOUND,
    STATUS_PENDING,
    STATUS_REVOKED,
)

_log = get_logger()

#: 绑定码前缀 —— 让它自识别（同时让"裸码"的匹配正则不会误伤正常消息）。
CODE_PREFIX = "NG"

#: 码字符集：去掉了易混的 0/O、1/I/L，便于人工抄写。
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

#: 每段的字符数，共 3 段 → 12 位 ≈ 59 bit。
CODE_SEGMENT = 4
CODE_SEGMENTS = 3

DEFAULT_TTL_SECONDS = 1800

#: 同一群在窗口内失败多少次后，暂时不再处理码。
MAX_FAILURES = 8
FAILURE_WINDOW = 300.0

#: 消费结果的取值。
CONSUME_OK = "ok"
CONSUME_NOT_FOUND = "not_found"
CONSUME_EXPIRED = "expired"
CONSUME_ALREADY_BOUND = "already_bound"
#: 码本身没问题，但**这个群已经有一条生效中的绑定**了。
CONSUME_GROUP_BOUND = "group_bound"
CONSUME_REVOKED = "revoked"
CONSUME_RATE_LIMITED = "rate_limited"


def generate_code() -> str:
    """生成一个绑定码，形如 ``NG-7K2M-9X4P-Q3RW``。

    用 ``secrets``（密码学安全随机）而不是 ``random`` —— 这是凭据，不是标识符。
    """
    segments = [
        "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_SEGMENT))
        for _ in range(CODE_SEGMENTS)
    ]
    return CODE_PREFIX + "-" + "-".join(segments)


def normalize_code(text: Any) -> str:
    """把用户发出来的码归一化：大写、去掉空白与分隔符。

    要容忍手抄时的常见出入：小写、多打空格、少打连字符。
    """
    if not isinstance(text, str):
        return ""
    token = "".join(ch for ch in text.upper() if ch not in " \t\r\n-")
    return token


def code_hash(code: Any) -> str:
    """码的存储形态。**明文从不落库。**"""
    token = normalize_code(code)
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class GroupBindings:
    """群绑定的读写。"""

    def __init__(self, store: Any = None, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._store = store
        self._ttl = max(60, int(ttl_seconds))
        #: group_ref → [失败次数, 窗口起点]
        self._failures: dict[str, list[float]] = {}
        #: group_ref → 备注（绑定成功后填充，避免每条消息都查库）
        self._labels: dict[str, str] = {}
        #: 当前可用待绑定码的哈希 → 过期时间。
        #: 命令门是同步判定，不能在处理消息时同步阻塞查库；缓存只在
        #: 创建、消费、撤销、删除和启动重载这些明确入口更新。
        self._pending: dict[str, float] = {}

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    # -- 创建 ---------------------------------------------------------------

    async def create(
        self, *, label: str, declared_no: str = "", created_by: str = ""
    ) -> str | None:
        """建一条绑定，返回绑定码（明文，**只返回这一次**）。失败返回 ``None``。"""
        if not self.ready:
            return None
        name = str(label or "").strip()[:64]
        if not name:
            return None
        code = generate_code()
        digest = code_hash(code)
        expires_at = time.time() + self._ttl
        ok = await self._store.create_binding(
            code_hash=digest,
            label=name,
            declared_no=str(declared_no or "").strip()[:32],
            expires_at=expires_at,
            created_by=str(created_by or "")[:128],
        )
        if ok:
            self._pending[digest] = expires_at
        return code if ok else None

    # -- 消费（群内发码）----------------------------------------------------

    async def consume(
        self,
        code: Any,
        *,
        group_ref: str,
        sender_ref: str = "",
        platform_id: str = "",
    ) -> tuple[str, Mapping[str, Any] | None]:
        """消费一个绑定码。返回 ``(结果, 绑定记录)``。

        **永不抛异常。** 结果取值见 ``CONSUME_*`` 常量。

        ``platform_id`` 是**在哪个机器人实例上**发出的这个码（AstrBot 的
        ``envelope.platform_id``）。为什么必须记它：QQ 开放平台「不同 bot 的群
        openid 不相同」——同一个真实群在不同机器人下是两个不同的 ``group_ref``，
        记下实例，面板才能如实回答"这个群属于哪个机器人"。
        """
        group = str(group_ref or "").strip()
        if not group:
            return CONSUME_NOT_FOUND, None

        if self._is_rate_limited(group):
            return CONSUME_RATE_LIMITED, None

        digest = code_hash(code)
        if not digest or not self.ready:
            self._note_failure(group)
            return CONSUME_NOT_FOUND, None

        record = await self._store.find_binding(digest)
        if not record:
            self._note_failure(group)
            return CONSUME_NOT_FOUND, None

        status = str(record.get("status") or "")
        if status == STATUS_REVOKED:
            self._pending.pop(digest, None)
            return CONSUME_REVOKED, record
        if status == STATUS_BOUND:
            # 已用过的码再发一次：不是错误，但也不该重新绑定（否则等于允许重放）
            self._pending.pop(digest, None)
            return CONSUME_ALREADY_BOUND, record
        if float(record.get("expires_at") or 0) < time.time():
            # 过期顺手标记撤销，避免它继续被反复尝试
            self._pending.pop(digest, None)
            await self._store.revoke_binding(code_hash=digest)
            return CONSUME_EXPIRED, record

        changed = await self._store.consume_binding(
            digest,
            group_ref=group,
            sender_ref=sender_ref,
            platform_id=platform_id,
        )
        if not changed:
            # 条件更新失败有两种可能，**必须查清楚是哪种**并如实回报
            # （只回一句"已经绑过了"会让用户不知道该去撤哪一条）：
            #   a. 这个群已有一条生效中的绑定 → 是把新码挡住了；
            #   b. 恰好被并发消费掉了（同一个码被另一个群抢先）。
            existing = await self._store.find_bound_for_group(group)
            if existing is not None and str(existing.get("code_hash") or "") != digest:
                # 不记失败：这是**合法**的码，只是这个群不接收新绑定。
                # 计入失败次数会让管理员正常操作触发限流。
                return CONSUME_GROUP_BOUND, existing
            return CONSUME_ALREADY_BOUND, record

        self._pending.pop(digest, None)
        self._labels[group] = str(record.get("label") or "")
        self._clear_failures(group)

        # ★ **绑定 = 把「新群默认模板」复制一份给这个群**（用户 2026-10-03 的模型）：
        #   「新建群，然后把你默认配置复制一遍到这个新建群不就好了？
        #     用户再改这个新建群的具体配置。」
        #
        # 复制之后该群就有了**自己独立的一份**配置 —— 以后他改哪项就改自己那份。
        # （上一版我试图做"未设置项跟随模板"的默认层，他一句「有那么复杂吗」
        #   点明了：复制一份最直白，不必区分"跟随 / 覆盖"。）
        #
        # ⚠️ 模板为空（还没配过模板）时，至少把审核开关打开 ——
        # 否则"绑定成功却完全不审核"看起来就像插件坏了。
        try:
            copied = await apply_template_to_group(self._store, group)
            _log.info("[N-Guard] 已把默认配置复制到新群 %s…（%d 项）", group[:12], copied)
        except Exception as exc:
            # 复制失败不影响绑定本身，但**必须留痕并给出下一步** ——
            # 否则表现为"绑好了却完全不审核"，而且毫无线索。
            _log.warning(
                "[N-Guard] 把默认配置复制到新群失败（%s）：%s —— "
                "绑定本身已成功；请到面板「群与绑定」给这个群点一次「配置」。",
                group[:12],
                type(exc).__name__,
            )

        _log.info(
            "[N-Guard] 群绑定成功：%s（自填群号 %s，平台 openid %s…）",
            record.get("label"),
            record.get("declared_no") or "未填",
            group[:12],
        )
        return CONSUME_OK, record

    # -- 查询与撤销 ---------------------------------------------------------

    async def reload_labels(self) -> int:
        """重载已绑定备注与当前可用的待绑定码。"""
        self._labels = {}
        self._pending = {}
        if not self.ready:
            return 0
        try:
            rows = await self._store.list_bindings()
        except Exception:
            return 0
        now = time.time()
        for row in rows:
            status = str(row.get("status") or "")
            if status == STATUS_BOUND and row.get("group_ref"):
                self._labels[str(row["group_ref"])] = str(row.get("label") or "")
            elif status == STATUS_PENDING:
                digest = str(row.get("code_hash") or "").strip().lower()
                expires_at = float(row.get("expires_at") or 0.0)
                if digest and expires_at > now:
                    self._pending[digest] = expires_at
        return len(self._labels)

    def accepts_code(self, code: Any, *, now: float | None = None) -> bool:
        """该明文码是否是当前仍然可用的待绑定码。只查内存，不阻塞事件循环。"""
        if not self.ready:
            return False
        digest = code_hash(code)
        if not digest:
            return False
        expires_at = self._pending.get(digest)
        if expires_at is None:
            return False
        current = time.time() if now is None else float(now)
        if expires_at <= current:
            self._pending.pop(digest, None)
            return False
        return True

    def label_of(self, group_ref: str) -> str:
        """取某群的可读备注；没有绑定则返回空串。

        **仅供显示。** 拿到空串时不要回退成"群号"之类的猜测 ——
        身份一律用 ``group_ref``。
        """
        return self._labels.get(str(group_ref or ""), "")

    async def list_records(self) -> list[Mapping[str, Any]]:
        if not self.ready:
            return []
        return list(await self._store.list_bindings())

    async def revoke(self, *, code: str = "", group_ref: str = "") -> int:
        """按**明文码**或**群标识**撤销。返回真正被改动的条数。"""
        removed = await self._store.revoke_binding(
            code_hash=code_hash(code) if code else "", group_ref=str(group_ref or "")
        )
        if removed:
            await self.reload_labels()
        return removed

    async def revoke_record(
        self, *, code_hash: str = "", group_ref: str = ""
    ) -> int:
        """按**库里已有的码哈希**撤销记录。返回真正被改动的条数。

        为什么要与 :meth:`revoke` 分开
        ------------------------------
        两条路收的东西**根本不是一回事**：

        * :meth:`revoke` 收**明文码**，内部再哈希 ——
          给"把码发出来撤销"这类拿得到明文的场景用；
        * 本方法收**存储中的哈希** —— 面板里只有哈希，没有明文
          （明文只在创建时返回过一次，**刻意不落库**），
          所以面板必须走这条路。

        ⚠️ 混用会**静默失效**：把哈希当明文塞给 :meth:`revoke`，得到的是
        "哈希的哈希"，查不到任何记录 → 撤销 0 条 → 调用方看到的是
        "没有报错"。这正是面板「撤销按钮点了没反应」的根因。

        ⚠️ ``group_ref`` 只对**已绑定**的记录有效。**待绑定（pending）**
        记录的 ``group_ref`` 是空串，按群撤销它永远匹配不到 ——
        它唯一的身份就是 ``code_hash``。
        """
        digest = str(code_hash or "").strip().lower()
        group = str(group_ref or "").strip()
        if not digest and not group:
            return 0
        removed = await self._store.revoke_binding(code_hash=digest, group_ref=group)
        if removed:
            await self.reload_labels()
        return removed

    async def delete_record(self, *, code_hash: str) -> int:
        """删除一条**已失效**的绑定记录（已撤销 / 未生效）。返回删除行数。

        生效中的绑定删不掉 —— 那是存储层的硬约束（``status != 'bound'``），
        这里只是把它暴露出来。要解绑请走 :meth:`revoke_record`。
        """
        if not self.ready:
            return 0
        digest = str(code_hash or "").strip().lower()
        if not digest:
            return 0
        removed = await self._store.delete_binding(digest)
        if removed:
            await self.reload_labels()
        return removed

    def pending_count(self) -> int:
        return len(self._failures)

    # -- 失败限流 -----------------------------------------------------------

    def _is_rate_limited(self, group_ref: str) -> bool:
        entry = self._failures.get(group_ref)
        if not entry:
            return False
        count, since = entry
        if time.time() - since > FAILURE_WINDOW:
            self._failures.pop(group_ref, None)
            return False
        return count >= MAX_FAILURES

    def _note_failure(self, group_ref: str) -> None:
        now = time.time()
        entry = self._failures.get(group_ref)
        if not entry or now - entry[1] > FAILURE_WINDOW:
            self._failures[group_ref] = [1.0, now]
            return
        entry[0] += 1
        if entry[0] == MAX_FAILURES:
            _log.warning(
                "[N-Guard] 群 %s… 在 %.0f 秒内 %d 次发送无效绑定码，已暂停处理该群的绑定码。",
                group_ref[:12],
                FAILURE_WINDOW,
                MAX_FAILURES,
            )

    def _clear_failures(self, group_ref: str) -> None:
        self._failures.pop(group_ref, None)

    def stats(self) -> Mapping[str, Any]:
        return {
            "ready": self.ready,
            "labels": len(self._labels),
            "ttl_seconds": self._ttl,
            "rate_limited_groups": sum(
                1 for group in self._failures if self._is_rate_limited(group)
            ),
        }


__all__ = [
    "CODE_ALPHABET",
    "CODE_PREFIX",
    "CONSUME_ALREADY_BOUND",
    "CONSUME_EXPIRED",
    "CONSUME_GROUP_BOUND",
    "CONSUME_NOT_FOUND",
    "CONSUME_OK",
    "CONSUME_RATE_LIMITED",
    "CONSUME_REVOKED",
    "DEFAULT_TTL_SECONDS",
    "GroupBindings",
    "code_hash",
    "generate_code",
    "normalize_code",
]
