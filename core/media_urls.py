"""剔除**平台自己生成的媒体下载链接** —— 让"可审核长度"不被机器生成的字符吃掉。

为什么单独一个文件
------------------
从 ``core/collect_nested.py`` 拆出：那支已贴着 400 行预算，而"识别并剔除平台媒体
直链"是一块**边界清晰的独立职责**（纯字符串处理，无任何其它依赖），按项目纪律
「逻辑膨胀要拆文件，不抬预算」搬到这里。

为什么非要剔它（用户 2026-10-07 的原始诉求）
-------------------------------------------
用户原话：「QQ 原始消息内容可能非常长，单条消息中含有大量链接之类的随机文本、
文件名之类的，这样会占用实际可审核消息内容的长度。」
真机实测：一条带 5 张图的聊天记录，其渲染文本里 5 个 ``multimedia.nt.qq.com.cn``
直链就能占掉上千字符 —— 把真正要审的话挤到单段上限之外，于是条目**明明很短**
也被判"单段过长"。

为什么只剔平台媒体域名、**绝不**剔用户自建站链接
------------------------------------------------
``multimedia.nt.qq.com.cn`` / ``open.gtimg.cn`` 这类是**机器生成的图片/视频下载
地址**，对内容审核没有任何信息量，被截断后更是完全无用 —— 剔掉它只有收益。
而 ``docs.qq.com`` / 用户自建站等链接**是用户自己贴的内容**，可能是要审的广告、
恶意链接；剔掉它等于**静默漏审**（本项目最忌讳的缺陷形态）。
因此本模块只按**域名白名单**剔平台媒体直链，其余一律原样保留。

范围
----
只作用于**引用内容**（``core/collect_nested.py`` 的遍历里）；发送者正文里的链接
一律保留 —— 同一理由（那可能是要审的内容）。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

__all__ = ["PLATFORM_MEDIA_HOSTS", "strip_platform_media_urls"]

#: **平台自己生成的媒体下载链接**域名（图片 / 视频直链）。
#: 只剔这些 —— 清单要**变短**而不是变长：每加一个都要能说清"它一定是机器生成的"。
PLATFORM_MEDIA_HOSTS: tuple[str, ...] = (
    "multimedia.nt.qq.com.cn",
    "open.gtimg.cn",
    "qq.ugcimg.cn",
    "gzc-download.ftn.qq.com",
)

#: 抓 URL 的形态：``http(s)://`` 后跟到空白为止（含全角空格，避免吃掉中英混排的边界）。
_URL_RE = re.compile(r"https?://[^\s\u3000]+", re.IGNORECASE)

#: 会被误抓进 URL 尾部的标点（含中英文）—— 逐字符剥掉，避免吃掉句末的句号 / 逗号。
#: ⚠️ 之所以要剥：真机里 URL 常紧贴中文标点（``…/download?x=1。``），
#: 不剥就会把句号并进 URL、连标点一起删。
_URL_TRAILING = "。，、；：！？）】》”』\"'.,;:!?)]}>"


def _is_platform_media_url(url: str) -> bool:
    """主机名是否属于"平台自己生成的媒体域名"（精确匹配域名或其子域）。"""
    try:
        host = urlsplit(url).hostname
    except ValueError:  # 畸形 URL（端口非法等）—— 不当成平台链接
        return False
    if not host:
        return False
    host = host.lower()
    return any(host == d or host.endswith("." + d) for d in PLATFORM_MEDIA_HOSTS)


def strip_platform_media_urls(text: Any) -> Any:
    """从文本里剔除**平台自己生成的媒体下载链接**，其余原样保留。

    返回剔除后的文本；被剔掉的字符数 = ``len(原) - len(结果)``，任何调用点都能算出来
    （用于排查"到底省了多少"）。**必须同时在"长度计算"与"送审文本"两处生效** ——
    只从长度里减、却仍把原文发出去，会造出"标记说读全了、实际被截了"的静默截断。

    非字符串**原样返回**（本函数要能被安全地插进既有的 ``item.get("content")`` 调用链，
    那里可能是 ``None`` / dict / 数字）。
    """
    if not isinstance(text, str) or not text:
        return text
    if not _URL_RE.search(text):
        return text

    out: list[str] = []
    last = 0
    for match in _URL_RE.finditer(text):
        raw = match.group(0)
        clean = raw.rstrip(_URL_TRAILING)
        trailing = raw[len(clean) :]
        if clean and _is_platform_media_url(clean):
            # 只丢 clean（媒体直链本体），保留尾随标点
            out.append(text[last : match.start()])
            out.append(trailing)
        else:
            out.append(text[last : match.end()])
        last = match.end()
    out.append(text[last:])
    return "".join(out)
