"""「提示词框架段」那个框的**预填**内容。

用户原话（2026-10-03，原样引用 —— 这是本模块最初存在的理由）：

    「不对，不是这样，我要求你把系统提示词直接给一个框，
      框里就填默认的系统提示词，我想改成什么样就是改成什么样。
      你干嘛不把那个框里是不是填充上？」

在此之前那个框**默认是空的** —— 他打开设置只看到一片空白，
于是"给了框"等于"什么都没给"。本模块让框里**直接显示当前的框架段**：他看到什么就能改什么。

2026-10-04 收敛（用户要求"两段拼接"，详见 :mod:`core.rules.llm_compose`）：
框里给的只是**框架段**（安全规则 / 输出格式 / 字段说明）——
**不含判定标准**。判定标准来自分群提示词，由插件在送审时拼在框架段后面。
因此这里取 :func:`core.rules.llm_compose._framework_prompt`，而不是
``_system_prompt``（后者含判定要求段与结尾提醒，那两段不归用户编辑）。

边界（重要）
------------
* **只影响面板显示**，不写配置、不改运行行为 ——
  他真动了并保存，才用他那份替换**框架段**；不动则一切照旧（内置三段）；
* 取不到一律返回空串：**绝不因为展示逻辑出错而改变配置值**。
"""

from __future__ import annotations

from typing import Any


def prefill_full_prompt(settings: Any) -> str:
    """当前的**框架段**全文（供面板预填那个框）。

    用**真实的拼装函数**算，而不是另写一份 —— 否则面板上显示的与真正送出去的
    迟早会不一致，那种"面板说的和实际做的不一样"最难查。
    """
    try:
        from core.rules.llm_compose import _framework_prompt

        return str(_framework_prompt(settings) or "")
    except Exception:
        return ""


__all__ = ["prefill_full_prompt"]
