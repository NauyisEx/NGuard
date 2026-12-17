"""QQ 群聊 Markdown 消息的**纯构造逻辑** —— 不 import astrbot、不碰平台 SDK。

为什么单独一个模块（而不是塞进 ``adapters/qq_official.py``）：

* ``qq_official.py`` 已 900+ 行、越过行数预算；而 Markdown 的
  「按钮文本解析」与「正文拼装」是**纯函数**，可以脱离平台与事件单测；
* 这两件事各自有独立的真机风险（按钮字段、图片语法），单独放便于**定点**验证，
  不必启动任何平台连接。

平台契约（2026-10-08 查证官方文档，逐条对照）
------------------------------------------------
* ``msg_type=2`` + ``markdown.content`` 即 Markdown 消息；**传了 markdown 后
  ``content`` / ``ark`` 必须为空**（官方原话：「传了 markdown 后此字段必须为空」）。
* markdown 与 ``media``（``msg_type=7``）**不能同一请求混发** ⇒ 内嵌图片
  只能走 ``![](公网url)``，由平台下载转存（且平台**不持久化**，
  url 失效时图片就渲染不出来）。
* ``keyboard`` 与 markdown **可以**同时带 —— 群聊接口明确写「可附带内嵌键盘」，
  官方示例就是 ``msg_type=2`` + ``markdown`` + ``keyboard``。
* 按钮文字上限 **10 字符**（官方 render_data.label 说明）。

★★ 图片**必须带尺寸提示**（2026-10-08 **真机受控实验**结论，不是推测）
-----------------------------------------------------------------------
官方「图片」示例是 ``![text #208px #320px](url)``。我们原本产出 ``![图片](url)``
（**无尺寸**）。真机把五种写法发进同一个群，逐条看渲染：

| 写法 | 结果 |
| :--- | :--- |
| `![](url)` | **空白**（无 alt 无尺寸） |
| `![图片](url)` | **方括号里写着"图片"两个字** —— 即**没被解析成图片**，alt 被当纯文字 |
| `![图片 #200px #200px](url)` | **正常显示** |
| `![图片 #200px #200px](另一域名 url)` | **正常显示**（⇒ 外部域名可用，**无白名单**） |
| 官方示例原样 | **正常显示** |

⇒ **尺寸是必需的**：缺了它平台不报错、只是不画图（平台默认
``force_verify_image_resource=false``，转存失败也不报错 —— 一类**静默失败**）。
因此本模块**绝不**产出"不带尺寸"的图片，也**绝不**在拿不到尺寸时退化成不带尺寸。
尺寸由调用方探测后传进来（见 :func:`image_markdown`）。

⚠️ 本模块只做「把用户输入翻译成平台结构」，**不做**任何网络调用，
也**不猜测**未在文档里确认的上限（例如行/列上限、markdown 字数上限）——
那些交给平台回答，并由上层如实回报（见 ``qq_official.send_group_markdown``）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

#: 按钮文字上限（官方 ``render_data.label``：最多 10 字符）。
MAX_BUTTON_LABEL_CHARS = 10

#: 指令按钮 / 跳转按钮的动作类型（官方 ``action.type``）。
#: * ``0`` 跳转：http 或小程序
#: * ``2`` 指令：自动在输入框插入 ``@bot data``
#: 回调按钮 ``1``（回调后台接口）本项目**不开放** —— 它需要使用者自建回调服务。
ACTION_JUMP = 0
ACTION_INSTRUCTION = 2

#: 权限：``0=指定用户 1=管理员 2=所有人``。这里一律「所有人」。
_PERMISSION_EVERYONE = 2

#: 按钮样式（官方 ``render_data.style``）：0 灰线框 / 1 蓝线框 / 3 白底红字 / 4 蓝底白字。
#: 统一用蓝色线框 —— 样式是纯展示选择，不引入第二套语义。
_STYLE_PRIMARY = 1


#: 只认**最简形态**：``![alt](http(s)://…)``（alt 里可带尺寸提示）。
#: 刻意**不写**完整 markdown 解析器 —— 认不出的形态由上层**报错提示**，绝不猜。
#: URL 参考组不含 ``)`` 与空白，避免把 `![a](u) 后面的文字` 整段吞掉。
_IMAGE_RE = re.compile(r"!\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
#: 尺寸提示形态：``#208px #320px``（官方示例），容忍空格与大小写。
_SIZE_RE = re.compile(r"#\s*(\d+)\s*px\s*#\s*(\d+)\s*px", re.IGNORECASE)

#: 按钮围栏块的**开标记**：独占一行的 ```` ```buttons ````。
_BTN_OPEN_RE = re.compile(r"^```buttons[ \t]*$", re.MULTILINE)
#: 完整的按钮围栏块（开标记 + 内容 + 独占一行的收标记）。
#: ``DOTALL`` 让内容跨行；``MULTILINE`` 让 ``^``/``$`` 认行首行尾。
_BTN_BLOCK_RE = re.compile(r"^```buttons[ \t]*\n(.*?)\n?^```[ \t]*$",
                           re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class ImageRef:
    """正文里的一处图片语法。``size`` 为 ``None`` 表示**没带尺寸提示**。"""

    alt: str
    url: str
    size: tuple[int, int] | None
    start: int
    end: int


def iter_images(text: str) -> list[ImageRef]:
    """列出正文里所有 ``![alt](url)``（含已带尺寸的）。"""
    out: list[ImageRef] = []
    for match in _IMAGE_RE.finditer(str(text or "")):
        alt = match.group(1)
        found = _SIZE_RE.search(alt)
        size = (int(found.group(1)), int(found.group(2))) if found else None
        out.append(ImageRef(alt=alt, url=match.group(2), size=size,
                            start=match.start(), end=match.end()))
    return out


def unsized_images(text: str) -> list[ImageRef]:
    """正文里**没带尺寸**的图片 —— 这些若不补尺寸就会**静默不显示**（真机结论）。"""
    return [ref for ref in iter_images(text) if ref.size is None]


def image_markdown(alt: str, url: str, size: tuple[int, int]) -> str:
    """产出一段**带尺寸**的图片 markdown。``size`` 是必需参数（见模块头）。"""
    width, height = int(size[0]), int(size[1])
    return f"![{alt} #{width}px #{height}px]({url})"


def apply_sizes(text: str, sizes: Mapping[str, tuple[int, int]]) -> str:
    """给正文里**所有没带尺寸**的图片补上尺寸（按 url 查表）。

    从后往前替换，避免前面替换后偏移量失效；同一个 url 出现多次也能各自补上。
    """
    body = str(text or "")
    for ref in reversed(unsized_images(body)):
        size = sizes.get(ref.url)
        if not size:
            continue
        alt = ref.alt.strip() or "图片"
        body = body[:ref.start] + image_markdown(alt, ref.url, size) + body[ref.end:]
    return body


def _classify_action(action: str) -> tuple[int, str]:
    """按动作文本判定按钮类型。返回 ``(type, data)``；无法判定返回 ``(-1, "")``。

    判据（**由用户输入决定，不让用户记 type 数字**）：

    * 以 ``/`` 开头 ⇒ 指令按钮（``type=2``）：点击等于在群里发一条 ``/命令``；
    * 以 ``http://`` / ``https://`` 开头 ⇒ 跳转按钮（``type=0``）。
    """
    if action.startswith("/"):
        return ACTION_INSTRUCTION, action
    if action.startswith("http://") or action.startswith("https://"):
        return ACTION_JUMP, action
    return -1, ""


def parse_buttons(raw: str) -> tuple[dict[str, Any], str]:
    """把「每行一个按钮」的文本解析成平台 ``keyboard`` 结构。

    输入格式：**每行** ``文案 | 动作``（``|`` 两边空格随意）。
    空行忽略。

    Returns:
        ``(keyboard, error)``：

        * 合法 → ``({"content": {"rows": [...]}}, "")``；
        * 无按钮（全空） → ``({}, "")``（调用方据此**不带** keyboard 字段）；
        * 非法 → ``({}, <指明第几行的错误说明>)``。

    ⚠️ **非法行一律报错、绝不静默跳过**：静默跳过会让用户看到一个
    "少了一个按钮"的结果却**无法知道原因** —— 那是本项目明令禁止的失败形态。
    """
    lines = str(raw or "").splitlines()
    rows: list[dict[str, Any]] = []
    for index, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        # 按**第一个** ``|`` 切分：动作里可能出现 ``|``（如 URL 查询串），
        # 文案里则基本不会 —— 这样切最不容易误伤。
        if "|" not in line:
            return {}, (
                f"第 {index} 行「{line.strip()}」缺少分隔符 —— "
                "格式应为「文案 | 动作」，例如 `签到 | /签到`。"
            )
        label, _, action = line.partition("|")
        label = label.strip()
        action = action.strip()
        if not label:
            return {}, f"第 {index} 行没有按钮文案（`|` 前面是空的）。"
        if len(label) > MAX_BUTTON_LABEL_CHARS:
            return {}, (
                f"第 {index} 行的按钮文案有 {len(label)} 个字符，"
                f"超过平台上限 {MAX_BUTTON_LABEL_CHARS} 字符。"
            )
        kind, data = _classify_action(action)
        if kind < 0:
            return {}, (
                f"第 {index} 行的动作「{action}」无法识别 —— "
                "它必须以 `/` 开头（指令按钮，例如 `/签到`），"
                "或以 `http://` / `https://` 开头（跳转按钮）。"
            )
        rows.append({"buttons": [_button(index, label, kind, data)]})

    if not rows:
        return {}, ""
    return {"content": {"rows": rows}}, ""


def extract_buttons_block(text: str) -> tuple[str, str, str]:
    """从正文里抽出 ```` ```buttons ```` 围栏块。

    返回 ``(去掉该块后的正文, 块内的按钮行文本, 错误说明)``。**错误非空时不可发送**。

    约定（2026-10-08 用户要求「一个框」后定的内联写法）：

    * 语言标签写 ``buttons``，块内**每行** ``文案 | 动作``（与 :func:`parse_buttons` 同）；
    * **只允许一个**块；出现多个 ⇒ 报错（绝不自己挑一个用）；
    * 块**写在哪一行都行** —— 我们会把它抽出来送 ``keyboard`` 字段，
      正文里**不留痕迹**（否则群里会看到 ```buttons 这种丑东西）；
    * 块存在但**为空** ⇒ 报错（静默丢按钮 = 用户以为有按钮、实际没有）。

    ⚠️ **块没有闭合**（少了收尾的 ```）也报错 —— 否则那几行会当**普通正文**发出去。

    ⚠️ 正文里**其它**围栏块（如 ```` ```text ````）**不处理、原样保留**：
    QQ 官方支持格式里没有代码块，我们没有理由替用户改写它。
    """
    body = str(text or "")
    opens = len(_BTN_OPEN_RE.findall(body))
    blocks = _BTN_BLOCK_RE.findall(body)
    if opens != len(blocks):
        return body, "", (
            "正文里的 ```buttons 块**没有闭合** —— 结尾少了独占一行的 ```。"
            "请补齐，或把这个块整段删掉。"
        )
    if len(blocks) > 1:
        return body, "", (
            f"正文里出现了 {len(blocks)} 个 ```buttons 块 —— **只允许一个**。"
            "请合并成一个，或删掉多余的。"
        )
    if not blocks:
        return body, "", ""
    inner = blocks[0]
    if not inner.strip():
        return body, "", (
            "```buttons 块是**空的** —— 里面至少要写一行 `文案 | 动作`，"
            "例如 `签到 | /签到`；不想要按钮就删掉整个块。"
        )
    cleaned = _BTN_BLOCK_RE.sub("", body, count=1)
    #: 抽走块之后会留下空行；收敛成最多一个空行，免得群里出现一大段空白。
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip("\n")
    return cleaned, inner, ""


def _button(index: int, label: str, kind: int, data: str) -> dict[str, Any]:
    """造一个按钮对象。字段照抄官方示例，不添油加醋。"""
    return {
        # 同一键盘内唯一。用行号即可，不引入额外状态。
        "id": f"btn_{index}",
        "render_data": {
            "label": label,
            # 点击后文字不变（官方：不传则保持不变；这里显式给同值，语义更直白）。
            "visited_label": label,
            "style": _STYLE_PRIMARY,
        },
        "action": {
            "type": kind,
            "data": data,
            "permission": {"type": _PERMISSION_EVERYONE},
        },
    }


__all__ = [
    "ACTION_INSTRUCTION", "ACTION_JUMP", "MAX_BUTTON_LABEL_CHARS",
    "ImageRef", "apply_sizes", "extract_buttons_block", "image_markdown",
    "iter_images", "parse_buttons", "unsized_images",
]
