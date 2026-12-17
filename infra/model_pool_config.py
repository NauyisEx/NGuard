"""并发额度：**配置归一化** + **额度组状态** —— 从 :mod:`infra.model_pool` 拆出。

为什么单独成模块：``infra/model_pool.py`` 贴着 400 行预算，而"用户填的那串配置
表达了什么 / 一组额度的状态长什么样"与"怎么调度在途计数"是两件事。
它们都是**纯数据**，可以脱离异步单测。

一条纪律、一条宽容，与一条**可见性**
------------------------------------
* **纪律**（在 :mod:`infra.groupfield_parsers` 里）：单项非法**抛可读的 ValueError** ——
  面板校验要靠它把"我填了却不生效"当场顶回去；
* **宽容**（在这里）：运行期装载时**逐项跳过**非法项并记日志 ——
  一处笔误不该把整池关掉（那会比"少限流"更糟：超限会复发）；
* **可见性**（v0.48.2 补）：跳过的项必须**说出来**。因为"被跳过"在运行期等于
  **槽位 0 = 不限流** —— 用户以为限住了，1302 照旧复发，而界面上看不出异常。
  "宽容"只在**不把信息丢掉**的前提下成立（见 :class:`ConcurrencyAnalysis`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from core.log import get_logger
from infra.groupfield_parsers import _parse_concurrency_list, concurrency_entry_unlimited

_log = get_logger()

#: 单个额度组的槽位上限。防有人填一个天文数字（如 9999999）把账算爆。
MAX_SLOTS = 1024


@dataclass
class GroupState:
    """一个**额度组**（= 一份凭证）的在途状态。

    刻意按组而不是按模型记账 —— 见 :mod:`infra.model_pool` 模块开头。
    """

    slots: int = 0                 #: 0 = 不限
    in_flight: int = 0             #: 当前在途数
    skipped_full: int = 0          #: 因"满"跳过几次（面板要看）
    cooldown_until: float = 0.0    #: 限流冷却截止时刻（epoch 秒）；0 = 不在冷却
    #: 谁还占着这个组的槽（``provider_id → 次数``）。**``release`` 靠它找对组**：
    #: 配置热更新会把某个 provider 换到别的额度组，而它已经占住的槽**仍留在旧组上**
    #: —— 若 release 只按"当前映射"去减，就会减到错误的组上，旧组的在途**永久残留**
    #: （静默少一个槽、越跑越窄、没有任何报错）。见
    #: ``e2e_model_pool_adversarial.py`` 的 ③-6 / ③-7 / ③-8。
    #: 不变量：``in_flight == sum(holders.values())``（只在"受限且真的占到了槽"时登记）。
    holders: dict = field(default_factory=dict)

    def as_dict(self, now: float) -> dict[str, Any]:
        remain = max(0.0, self.cooldown_until - now)
        return {
            "slots": self.slots,
            "in_flight": self.in_flight,
            "skipped_full": self.skipped_full,
            "unlimited": self.slots <= 0,
            "cooling": remain > 0,
            "cooldown_remaining": int(remain),
        }


@dataclass
class ConcurrencyAnalysis:
    """一次配置归一化的**完整结果** —— 不只是"生效了哪些"，还有"哪些没生效、为什么"。

    为什么要把"没生效的"也带出来（2026-10-06 QA 对抗性验证抓出的静默失效）：
    ``normalize_concurrency`` 原本对无法解析 / 无法匹配的项**只记一行 warning 就跳过**，
    而"被跳过"在运行期等于**槽位 0 = 不限流**。最危险的现实场景是用户写
    ``Cheap/Key1=1`` 而真实 provider id 是 ``cheap/key1``（**只是大小写不同**）——
    于是这个 provider 静默变成不限流，用户以为限住了，1302 照旧复发，
    而界面上**看不出任何异常**。所以这里把三类"没生效"分门别类带出来供面板显示：

    * :attr:`unmatched` —— 声明了、但**没匹配到任何已知模型**（多半是大小写/拼写）；
    * :attr:`dropped` —— **根本没解析成功**（格式不合法）；
    * :attr:`conflicts` —— 同一个额度组声明了**不同**槽位数（运行期取最后一条，并记在这里）。

    ⚠️ ``unlimited`` 与上面三类**不是一回事**：它是用户**显式写的 0**（= 不限），
    是意图而不是错误 —— 混进告警里就等于把用户的意图当成问题来报。
    """

    #: 生效的额度表 ``{provider_id: (槽位数, 额度组名)}``。
    table: dict[str, tuple[int, str]] = field(default_factory=dict)
    #: 声明了但没匹配到任何已知模型（**仅当调用方给了模型清单**才可能非空）。
    unmatched: list[str] = field(default_factory=list)
    #: 解析失败被跳过的项及其原因。
    dropped: list[dict[str, str]] = field(default_factory=list)
    #: 用户**显式**声明"不限"（``provider=0``）的 provider。
    unlimited: list[str] = field(default_factory=list)
    #: 同一额度组声明了不同槽位数（运行时降级：取最后一条生效）。
    conflicts: list[str] = field(default_factory=list)
    #: **是否真的做过"匹配检查"**。False = 调用方没给模型清单（如拿不到 context）——
    #: 此时 ``unmatched`` 必为空，面板必须说"没检查"，**不许**当成"全都匹配上了"。
    checked: bool = False


def normalize_concurrency(concurrency: Any) -> dict[str, tuple[int, str]]:
    """把任意提交形态归一化成 ``{provider_id: (槽位数, 额度组名)}``。

    只看"生效了哪些"。需要知道"哪些没生效、为什么"请用 :func:`analyze_concurrency`
    （``ModelPool`` 走的就是它，原因要显示在面板上）。
    """
    return analyze_concurrency(concurrency).table


def analyze_concurrency(
    concurrency: Any, *, known_providers: Any = None
) -> ConcurrencyAnalysis:
    """归一化，并**如实报告**哪些声明没生效（这是本模块存在的意义）。

    接受的形态：
    * ``Mapping``：``{"pid": 4}`` 或 ``{"pid": (4, "组名")}``（测试/内部直接喂）；
    * ``list`` / ``tuple``：面板提交的清单，每项形如 ``pid=4`` 或 ``pid=4@组名``；
    * 多行字符串：同上，按换行/逗号/分号拆。

    ``#`` 之后视为注释（便于在面板里就地写说明），空行忽略。

    ``known_providers`` 是**可选的**已知 provider id 集合：

    * 给了（哪怕空集合）⇒ 逐项核对，对不上的进 :attr:`ConcurrencyAnalysis.unmatched`；
    * 没给（``None``）⇒ **不做匹配检查**，``checked=False``。这条很重要：
      拿不到 AstrBot 的模型清单时若假装"检查过了、全都匹配"，就会给出一个
      比没有更糟的信号（本项目已经栽过一次"像验证其实什么都没验证"）。

    ★ **运行期不许抛**：单项格式错误逐项跳过并记入 :attr:`dropped`（模块开头"宽容"）。
    唯一的例外是 ``Mapping`` 形态里塞了非数字值（``{"a": "abc"}``）—— 那是**内部/测试**
    的调用错误，不是用户配置，由调用方 ``ModelPool.configure`` 统一兜底记日志。
    """
    checked = known_providers is not None
    known = {str(pid) for pid in (known_providers or ())}
    table: dict[str, tuple[int, str]] = {}
    #: provider 的**声明顺序** —— "同组冲突取最后一条生效"要靠它说话。
    order: list[str] = []
    dropped: list[dict[str, str]] = []
    unlimited: list[str] = []

    if isinstance(concurrency, Mapping):
        for pid, value in concurrency.items():
            key = str(pid or "").strip()
            if not key:
                continue
            if isinstance(value, (tuple, list)) and len(value) == 2:
                slots = int(value[0])
                group = str(value[1] or key).strip() or key
            else:
                slots = int(value)
                group = key
            # 显式 0 = 不限（与 ``GroupState.slots <= 0`` 的语义一致）。
            if slots <= 0:
                unlimited.append(key)
                continue
            table[key] = (_clamp(slots), group)
            order.append(key)
    else:
        for token in _split_items(concurrency):
            zero_pid = concurrency_entry_unlimited(token)
            if zero_pid:
                unlimited.append(zero_pid)
                continue
            try:
                one = _parse_concurrency_list([token])
            except ValueError as exc:
                # 逐项跳过并记日志 —— 见模块开头的"宽容"。"跳过"不是终点：
                # 它还会进 `dropped`，面板与日志都要能看出它被丢了（而不是以为没配过）。
                _log.warning("[N-Guard] 并发额度项无法解析，已跳过：%s（%s）", token, exc)
                dropped.append({"item": token, "reason": str(exc)})
                continue
            for pid, (slots, group) in one.items():
                table[pid] = (_clamp(slots), group or pid)
                order.append(pid)

    # 「声明了但没匹配到」—— 大小写不一致是最常见的成因，也是最危险的一种
    # （用户以为限住了，实际不限流，界面上一点异常都看不出）。
    unmatched = [pid for pid in table if checked and pid not in known]

    # 「同组不同槽位」——运行期**不许抛**（装配期/运行期不能因配置中断审核），
    # 所以这里记录冲突，并如实说明"按最后一条生效"，而不是静默地取最后一条。
    conflicts: list[str] = []
    first_of_group: dict[str, tuple[str, int]] = {}
    for pid in order:
        slots, group = table[pid]
        seen = first_of_group.get(group)
        if seen is None:
            first_of_group[group] = (pid, slots)
        elif seen[1] != slots:
            conflicts.append(
                f"额度组「{group}」声明了不同的槽位数："
                f"{seen[0]}={seen[1]}@{group} 与 {pid}={slots}@{group} —— "
                f"运行期按**最后一条**（{pid}={slots}）生效，前面那个数字被覆盖了。"
                f"请把它们改成同一个数字（面板保存时会直接报错拦下）。"
            )

    return ConcurrencyAnalysis(
        table=table,
        unmatched=unmatched,
        dropped=dropped,
        unlimited=unlimited,
        conflicts=conflicts,
        checked=checked,
    )


def _split_items(concurrency: Any) -> list[str]:
    """把清单拆成一项一项（去注释、去空白、丢空行）。"""
    if concurrency is None:
        return []
    if isinstance(concurrency, str):
        parts = concurrency.replace(";", "\n").replace("，", "\n").replace(",", "\n").splitlines()
    elif isinstance(concurrency, (list, tuple, set, frozenset)):
        parts = [str(p) for p in concurrency]
    else:
        parts = [str(concurrency)]
    out: list[str] = []
    for part in parts:
        token = str(part).split("#", 1)[0].strip()
        if token:
            out.append(token)
    return out


def _clamp(slots: int) -> int:
    return max(1, min(MAX_SLOTS, int(slots)))


__all__ = [
    "MAX_SLOTS",
    "ConcurrencyAnalysis",
    "GroupState",
    "analyze_concurrency",
    "normalize_concurrency",
]
