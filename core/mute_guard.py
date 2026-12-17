"""短窗内**不重复禁言同一成员**的保护。

为什么要它
----------
危险词是"命中即直接禁言"。若有人在被禁言生效之前连发几条（或几条都命中），
每条都会再发一次禁言请求 —— 那既没有意义（他已经在禁言里了），
又会把机器人推向平台限流（撤回限 10 次/秒），属于**自己制造的一次小 DoS**。
安全审计把这一项列为阻断级（2026-10-13）。

★ 四条边界，缺一不可
--------------------
1. **只抑制 MUTE，绝不抑制 RECALL**。每条命中危险词的消息**都必须撤** ——
   抑制撤回就是"静默少做"，那是本项目头号敌人（用户要的是内容消失）。
2. **只对"固定时长通道"生效**（危险词）。既有的"按违规次数递增禁言"**不受影响**：
   那条路径上"再禁一次"是**有意义的**（它会把禁言时长升级），
   被这个冷却吞掉就变成了"配了递增却不生效"。
3. **被抑制的事实必须可见**：写一条动作执行证据（`ok=False` /
   `code="suppressed_recent"`）+ 阶段 note + 日志。**静默跳过等于没做**。
4. ★ **窗口跟随那次禁言的实际时长**（2026-10-13 真机事故新增，见
   :func:`effective_window`）：窗口原先恒为 30 秒，用户把时长改成 1 秒之后，
   它就成了"人已经解禁、我们却还拒绝再禁" ⇒ 表象是"连续发违规消息禁不上"，
   而用户的第一反应是"**是不是 QQ 平台在限流**" —— 把我们的缺陷说成平台的问题，
   是最不能接受的一种形态。

为什么不落盘
------------
它是一个"几十秒的防抖"，跨进程重启后归零**不会**造成错误决定（最坏是多重禁一次，
而这本来就是平台允许的）。落盘反而要多一张表、多一次每消息写库。
⇒ 选择内存有界（``MAX_KEYS``）+ **如实声明重启归零**，不假装它是持久配额。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

#: 冷却窗口的**上限**（秒）。取值理由：危险词的固定禁言默认 600 秒，
#: 而"连发几条"通常发生在几秒内；30 秒足以覆盖这种爆发，
#: 又不会长到把"隔一会儿又发一次"（那是**真的又犯了一次**）误判成重复。
#:
#: ⚠️ 它是**上限**，不是**恒定值**：一次禁言真正对应的窗口由
#: :func:`effective_window` 算出（禁言时长更短时窗口就更短）。
#: 把这里当成恒等 30 用，是 2026-10-13 真机事故的成因。
WINDOW_SECONDS = 30.0

#: 内存里最多记多少个 (群, 成员)。有界是纪律：不设上限的缓存就是内存泄漏。
MAX_KEYS = 512


def effective_window(*, configured: float, mute_seconds: float) -> float:
    """一次禁言对应的**防抖窗口**（秒）= 那次禁言**还没到期**的那段时间。

    规则（``configured`` **先钳到 ≥ 0**）：

    * ``mute_seconds > 0`` ⇒ ``min(max(0, configured), mute_seconds)``；
    * ``mute_seconds <= 0``（拿不到时长，例如老调用点没传）⇒ ``max(0, configured)``
      —— **保守方向**：宁可维持原来的 30 秒，也**不许**把窗口缩成 0
      （那等于静默取消防抖）。

    ⚠️ 口径注（2026-10-13 独立复核提出，**注释与代码必须一字对应**）：``configured``
    为**负**时返回 ``0.0``，因此"返回值绝不大于 ``configured``"这条在负输入上
    字面不成立。该路径**运行期不可达** —— 唯一调用方传的是 ``self._window``，
    而 ``MuteGuard.__init__`` 已经钳到 ``max(0.0, ...)``。这里显式写出，是为了
    不让读者以为下界未被处理（本项目纪律：注释与代码不符**也是缺陷**）。

    ★ 为什么必须跟随禁言时长（2026-10-13 真机事故）
    ------------------------------------------------
    窗口原先**恒为 30 秒**，取值理由是"危险词的固定禁言默认 600 秒、
    连发通常发生在几秒内"。用户把时长改成 **1 秒** 之后，这条理由就不成立了：
    他 1 秒就解禁、可以正常说话了，我们却还拒绝再禁 **29 秒**。
    真机证据（生产库 ``action_evidence``）：5 次 ``suppressed_recent`` **全部**落在
    上次禁言后 30 秒内，5 次真的执行**全部**落在 30 秒外 —— 判据本身工作正常，
    是**参数与用户配置不匹配**。

    为什么这样**不**削弱安全性质
    ---------------------------
    返回值**绝不超过** ``configured`` ⇒"同一成员最多每 30 秒一次禁言"这条上界
    只会变紧、不会变松。最坏情况（``mute_seconds=1``）退化成"每 1 秒最多一次禁言"，
    即 **1 次/秒/成员**，仍然与消息数量**无关**（有人在 1 秒里发 20 条，
    也只会产生 1 次禁言请求）—— 安全审计要挡的"自己制造的小 DoS"照样成立。
    """
    try:
        limit = max(0.0, float(configured))
    except (TypeError, ValueError):
        limit = WINDOW_SECONDS
    try:
        seconds = float(mute_seconds or 0.0)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds <= 0.0:
        return limit
    return min(limit, seconds)


class MuteGuard:
    """记录"刚刚禁言过谁 **+ 禁了多久**"，供动作层跳过重复禁言。

    线程模型：与流水线一致为**单线程事件循环**，所以只用一把普通字典即可；
    不引入锁 —— 引入锁反而给人"这里并发安全"的错觉，而真正的并发点（sqlite）
    在存储层已经用锁保护。
    """

    __slots__ = ("_seen", "_window", "_max_keys")

    def __init__(
        self, window: float = WINDOW_SECONDS, max_keys: int = MAX_KEYS
    ) -> None:
        self._window = max(0.0, float(window))
        self._max_keys = max(1, int(max_keys))
        #: (群, 成员) → (上次**真的执行**禁言的时刻, 那一次的禁言秒数)。
        #: ⚠️ 秒数必须**一起**记：窗口要跟随它算（见 :func:`effective_window`）。
        #: 只记时刻 = 回到"窗口恒为 30 秒"那个缺陷。
        self._seen: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()

    def allow(
        self,
        group_ref: Any,
        sender_ref: Any,
        now: Any,
        *,
        mute_seconds: Any = 0,
    ) -> bool:
        """返回**是否应当真的执行这次禁言**（``False`` = 应跳过）。

        ⚠️ 语义是"**查询并登记**"：返回 ``True`` 时会把当前时刻**与本次禁言秒数**
        记下来（调用方随即就要去禁言）；返回 ``False`` 时**不更新**记录
        （否则连发五条会把窗口不断往后推，变成"永远禁不上"）。

        ``mute_seconds`` 是**本次**要禁的秒数，它**不参与**"这次放不放行"的判断
        （判断看的是**上一次**那次禁言还没到期没有），只决定**这次**被记下来的
        时长 —— 下一次来问的人会用它算窗口。
        """
        group = str(group_ref or "")
        sender = str(sender_ref or "")
        if not group or not sender:
            #: 拿不到键就无法判重 —— 宁可**照做**（放行），也不许凭"缺键"静默跳过禁言。
            return True
        moment = float(now or 0.0)
        key = (group, sender)
        last = self._seen.get(key)
        if last is not None:
            last_moment, last_seconds = last
            window = effective_window(
                configured=self._window, mute_seconds=last_seconds
            )
            if moment > 0 and (moment - last_moment) < window:
                #: 命中冷却：把它挪到末尾（保持 LRU 顺序），但**不**改时刻。
                self._seen.move_to_end(key)
                return False
        try:
            seconds = float(mute_seconds or 0.0)
        except (TypeError, ValueError):
            seconds = 0.0
        self._seen[key] = (moment, seconds)
        self._seen.move_to_end(key)
        while len(self._seen) > self._max_keys:
            self._seen.popitem(last=False)
        return True

    def window_in_force(self, group_ref: Any, sender_ref: Any) -> float:
        """该成员**上次那次禁言**对应的冷却窗口（秒）；无记录时返回 ``self._window``。

        给证据文案用（``suppressed_recent`` 的 ``detail``）：那里必须说**实际生效**
        的秒数 —— 写死 30 会把"1 秒禁言"那一次的**证据写成假话**，而证据是事后
        唯一能回答"到底为什么没禁"的东西。把假话写进证据，比不写更糟。
        """
        last = self._seen.get((str(group_ref or ""), str(sender_ref or "")))
        if last is None:
            return self._window
        return effective_window(configured=self._window, mute_seconds=last[1])

    def size(self) -> int:
        """当前记住了多少个键（供自检/测试用 —— 有界性可断言）。"""
        return len(self._seen)


__all__ = ["MAX_KEYS", "WINDOW_SECONDS", "MuteGuard", "effective_window"]
