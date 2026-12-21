"""素材获取 —— 只依赖标准库。

为什么用 ``urllib`` 而不是 aiohttp
----------------------------------
旧项目验证过的做法：标准库 ``urllib`` 跑在线程池里，配 ``Content-Length``
预检 + 流式限读。理由有三：

1. **零第三方依赖** —— ``requirements.txt`` 里多一个包就多一份安装失败的风险；
2. **限读是硬需求** —— URL 来自不可信来源，不设上限等于开放内存耗尽攻击面；
3. **同步 IO 丢线程池**，不阻塞事件循环，效果与异步客户端等价（素材是低频操作）。

时间约束
--------
平台给的附件 URL **有时效**（``file_info`` 带 ``ttl``），因此取字节必须在
消息到达的当下完成，不能排队延后。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import urllib.error
import urllib.request
from typing import Any, Sequence

from core import review_defaults as defaults
from core.log import get_logger
from core.models import MediaResult

from .media_local import read_local

_log = get_logger()

#: 单次读取的分块大小（64 KiB）。够大以减少系统调用，够小以控制内存峰值。
_CHUNK = 64 * 1024

USER_AGENT = "N-Guard/0.1"

DEFAULT_MAX_BYTES = defaults.IMAGE_MB * 1024 * 1024
DEFAULT_TIMEOUT = 10.0

#: 1 MiB，配置里按 MB 填、代码里按字节算 —— 单位换算只留这一处。
MB = 1024 * 1024


def sha256_hex(data: bytes) -> str:
    """素材指纹。用于图片黑名单与缓存 —— 内容相同则指纹相同。"""
    return hashlib.sha256(data).hexdigest()


def _host_of(url: str) -> str:
    """取出 URL 的主机名（含端口则去掉端口，IPv6 保留方括号内的地址）。"""
    try:
        from urllib.parse import urlsplit

        host = urlsplit(url).hostname or ""
    except Exception:
        return ""
    return host.strip().lower()


#: 明确禁止的主机名（内网常用名）。
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "metadata.google.internal"}
)

#: 禁止的域名后缀 —— 这些后缀按约定只在内网解析。
_BLOCKED_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal", ".home.arpa")


def is_blocked_host(url: str) -> bool:
    """判断 URL 是否指向内网 / 回环 / 链路本地地址（SSRF 防护）。

    为什么需要它：素材地址来自**不可信的事件体**。若不设防，一条构造过的消息
    就能让机器人去请求 ``http://169.254.169.254/...``（云元数据服务）或内网服务，
    把响应字节当成"图片"处理。

    **能力边界（诚实说明）**：这里只拦 IP 字面量与已知内网域名。
    DNS 重绑定（域名解析到内网 IP）**拦不住** —— 那需要"解析后固定 IP 再连接"，
    标准库 ``urllib`` 不提供这个钩子。要彻底解决得换成自建连接器，
    当前收益不值这个复杂度；已在此记录为已知限制。
    """
    host = _host_of(url)
    if not host:
        return True  # 取不出主机名，一律拒绝
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        return True
    try:
        import ipaddress

        address = ipaddress.ip_address(host)
    except ValueError:
        return False  # 不是 IP 字面量 → 交给上面的域名规则
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


class UrlMediaFetcher:
    """从 HTTPS/HTTP 地址取素材字节。实现 :class:`core.ports.MediaPort`。

    ``local_roots`` 非空时，**额外**接受落在这些目录内的本地文件路径 ——
    因为 AstrBot 会把已下载的图片组件地址改写成本地路径
    （见 :mod:`infra.media_local` 的说明）。白名单之外的本地路径一律拒绝。
    """

    def __init__(
        self, *, user_agent: str = USER_AGENT, local_roots: Sequence[Any] = ()
    ) -> None:
        self._user_agent = user_agent
        self._local_roots = tuple(local_roots or ())

    async def fetch(
        self, url: str, *, max_bytes: int = DEFAULT_MAX_BYTES, timeout: float = DEFAULT_TIMEOUT
    ) -> MediaResult:
        """取字节。**永不抛异常。**"""
        if not isinstance(url, str) or not url.strip():
            return MediaResult.failure("missing", "空地址")
        scheme = url.split(":", 1)[0].lower()
        if scheme not in ("http", "https"):
            # 只允许 http(s)：file:// 之类会让"下载"变成任意文件读取。
            # 唯一的例外是 AstrBot 自己下载好的本地素材（受限白名单，见 media_local）。
            limit = max(1024, int(max_bytes)) if max_bytes else DEFAULT_MAX_BYTES
            local = await asyncio.to_thread(
                read_local, url, self._local_roots, max_bytes=limit
            )
            if local is not None:
                return local
            return MediaResult.failure("bad_scheme", scheme)
        if is_blocked_host(url):
            # 内网 / 回环 / 链路本地一律拒绝（SSRF 防护）
            return MediaResult.failure("blocked_host", _host_of(url))

        limit = max(1024, int(max_bytes)) if max_bytes else DEFAULT_MAX_BYTES
        try:
            return await asyncio.to_thread(self._download, url, limit, float(timeout))
        except Exception as exc:  # to_thread 本身出错（极罕见）
            return MediaResult.failure("error", type(exc).__name__)

    # -- 同步部分（跑在线程池）----------------------------------------------

    def _download(self, url: str, max_bytes: int, timeout: float) -> MediaResult:
        request = urllib.request.Request(url, headers={"User-Agent": self._user_agent})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                declared = response.headers.get("Content-Length")
                if _declared_too_large(declared, max_bytes):
                    return MediaResult.failure("too_large", f"Content-Length={declared}")

                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = response.read(min(_CHUNK, max_bytes - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        # 服务端没给 Content-Length 或给了假值时的兜底
                        return MediaResult.failure("too_large", "流式读取超上限")
                    chunks.append(chunk)
        except TimeoutError as exc:
            # 读写/连接超时必须单列一个码：排障时"超时"和"网络不通"要分开 ——
            # 旧写法把它落进通用 error，用户看到的是 type(exc).__name__，无法据码处理。
            return MediaResult.failure("timeout", type(exc).__name__)
        except urllib.error.HTTPError as exc:
            return MediaResult.failure("http_error", str(exc.code))
        except urllib.error.URLError as exc:
            # 连接阶段超时会被 urllib 包进 URLError（reason 为 TimeoutError），同样归入 timeout
            if isinstance(getattr(exc, "reason", None), TimeoutError):
                return MediaResult.failure("timeout", "URLError(timeout)")
            return MediaResult.failure("network_error", type(exc.reason).__name__)
        except Exception as exc:
            return MediaResult.failure("error", type(exc).__name__)

        data = b"".join(chunks)
        if not data:
            return MediaResult.failure("empty", "空响应")
        return MediaResult.success(data)


def _declared_too_large(declared: object, max_bytes: int) -> bool:
    """``Content-Length`` 预检。拿不到或非数字时返回 ``False``（交给流式限读兜底）。"""
    if declared is None:
        return False
    try:
        return int(str(declared).strip()) > max_bytes
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# 送审归一化（可选增强：Pillow）
# ---------------------------------------------------------------------------
#
# 为什么需要它（都是真机上踩过的）：
#   * **动图**（GIF/WebP）直接送审，很多视觉模型只认首帧甚至直接报错 → 取首帧；
#   * **带透明通道**（PNG/WebP）转 JPEG 时透明会变**黑块**，模型看到一团黑 →
#     先合成到白底；
#   * **大图**（手机原图动辄 5–10 MB）既慢又贵 → 等比缩长边；
#   * **格式五花八门**（HEIF / BMP / TIFF…）模型未必认 → 统一转成 jpeg/png。
#
# 三条纪律（照抄旧项目被验证过的做法）：
#   1. 已是"可直接送审"的格式 → **透传不重编码**（省 CPU、少一次有损压缩）；
#   2. 缺 Pillow / 解码失败 / 非图片 → 返回 ``None``，**调用方保留原字节**，
#      绝不因为"压缩失败"就把整条消息丢掉；
#   3. 有损压缩只做一次，且质量可配 —— 反复重编码会把图压糊，反而影响判定。

#: Pillow 是**可选增强**：AstrBot 自己就依赖它（``pillow>=11.2.1``），
#: 所以正常环境一定有；但本插件不把它写进 requirements.txt
#: （见该文件的说明：只允许写确定存在且钉死版本的必需依赖）。
def pillow_available() -> bool:
    try:
        from PIL import Image  # noqa: F401

        return True
    except Exception:
        return False


#: 默认"可直接送审、免转换"的格式。这些是主流视觉模型都吃的基础格式。
DEFAULT_SUPPORTED_FORMATS: tuple[str, ...] = ("jpeg", "jpg", "png", "webp", "gif")


def read_image_size(data: Any) -> tuple[int, int] | None:
    """从图片字节里读出 ``(宽, 高)``。**永不抛异常**；读不出返回 ``None``。

    存在理由（2026-10-08 真机定位的缺陷）：QQ 群聊 Markdown 的图片**必须**带
    尺寸提示 ``![alt #宽px #高px](url)`` —— 不带尺寸时平台**不解析成图片**、
    把 alt 当纯文字渲染（表现为"空白"或"方括号里几个字"），且**不报错**。
    ⇒ 我们要在发送前**自己**读出真实宽高填进去。

    ⚠️ 只用 ``open()``、**不** ``load()``：尺寸在文件头里，不解码像素 ⇒
    对"小文件、大像素"的解压炸弹天然免疫（对比 :func:`normalize_image_bytes`
    要真解码、所以必须另设像素上限）。因此这里也**不设** ``max_pixels``。

    Pillow 缺失（可选增强，见其说明）时返回 ``None`` —— 由调用方**如实报错**，
    绝不退化成"不带尺寸"（那正好复现上面的静默空白）。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    try:
        import io

        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(bytes(data))) as image:
            width, height = image.size
            w, h = int(width), int(height)
    except Exception as exc:
        _log.debug("[N-Guard] 读图片尺寸失败：%s", type(exc).__name__)
        return None
    if w <= 0 or h <= 0:
        return None
    return w, h


#: 归一化的默认参数。
DEFAULT_CONVERT_FORMAT = "jpeg"
DEFAULT_CONVERT_MAX_SIDE = defaults.VISION_MAX_SIDE
DEFAULT_CONVERT_QUALITY = 85

#: 归一化解码的**像素上限**（16M 像素 ≈ 4000×4000，覆盖手机原图与 4K 截图）。
#:
#: 为什么必须有它：下载闸门只管**文件字节**，管不住「小文件、大像素」的解压炸弹 ——
#: 实测一张 160KB 的 7000×7000 纯色 PNG，解码峰值工作集可达数百 MB。
#: 超过此上限时**拒绝解码并返回 ``None``**，调用方保留原字节（≤ ``image_max_bytes``）
#: 继续走 —— 既不放大内存，也不丢消息。选取理由见 :func:`normalize_image_bytes`。
DEFAULT_MAX_PIXELS = 16_000_000


def normalize_image_bytes(
    data: Any,
    *,
    fmt: str = DEFAULT_CONVERT_FORMAT,
    max_side: int = 0,
    quality: int = 0,
    supported_formats: Sequence[str] = (),
    force: bool = False,
    max_pixels: int = 0,
) -> bytes | None:
    """图片送审归一化：动图取首帧 → 白底合成 → 等比缩长边 → 转目标格式。

    * ``supported_formats`` 内的格式**默认透传**（已是可送审格式，无需重编码）；
    * ``force=True``（体积预算重编码）时**强制转换**，即便格式本可直接送审；
    * ``max_pixels`` 为解码像素上限（``0`` 用 :data:`DEFAULT_MAX_PIXELS`）：
      超过则**拒绝解码**并返回 ``None``（详见该常量的理由）；
    * 缺 Pillow / 解码失败 / 非图片 / 像素过多 → 返回 ``None``，
      **调用方保留原字节**（绝不因为压缩失败就丢掉整条消息）。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    try:
        import io

        from PIL import Image
    except Exception:
        # 没有 Pillow：降级为"不归一化"，由调用方决定怎么办（不静默）
        return None
    try:
        with Image.open(io.BytesIO(bytes(data))) as image:
            source_format = str(image.format or "").lower()
            limit = max(0, int(max_side or 0))
            # ⚠️ 这里**不能**只看格式就透传：旧项目是那么做的，
            # 结果一张 3000px 的 PNG（格式"可送审"）被原样送出去 ——
            # 用户要求的"单张大图先压缩"就落空了。
            # 透传的前提是「格式可送审 **且** 不需要缩放」。
            need_resize = False
            if limit > 0:
                try:
                    need_resize = max(image.size) > limit
                except Exception:
                    need_resize = False
            if (
                not force
                and not need_resize
                and supported_formats
                and source_format in supported_formats
            ):
                return bytes(data)
            # 像素上限预检：必须在 convert/decode **之前**，否则"小文件大像素"
            # 的解压炸弹会把内存撑到数百 MB。``image.size`` 只读文件头，代价极小。
            limit_pixels = int(max_pixels or 0) or DEFAULT_MAX_PIXELS
            if limit_pixels > 0:
                try:
                    pixels = int(image.size[0]) * int(image.size[1])
                except Exception:
                    pixels = 0
                if pixels > limit_pixels:
                    #: ★ v0.68.2：**先缩再送**，不再"整张拒绝"。
                    #:
                    #: 真机事故（2026-10-23）：48MP 手机原图在这里被拒 ⇒ 调用方退回
                    #: "原字节送审" ⇒ 4.63 MiB 的 base64 把视觉模型拖到 8 次 12s 超时
                    #: （实测 131 秒）才撤回。**拒绝解码**本意是防内存放大，但它的
                    #: 副作用是"把一张 4.6 MiB 的原图原样发出去"，比缩放贵得多。
                    #:
                    #: ``draft()`` 在 **JPEG 解码阶段**就按 1/2、1/4、1/8 抽样，
                    #: 峰值内存随解码尺寸一起降 —— 正好是这道闸门想守的东西。
                    #: 只对 JPEG 有效（PNG/WebP 上它是 no-op），所以下面要**再验一次**
                    #: 实际像素：仍超限就保持原来的"拒绝"行为，绝不放行。
                    shrunk = False
                    try:
                        #: ⚠️ ``draft`` 用的是**整数除法**挑缩放档位
                        #: （``min(w // target_w, h // target_h)``，只在 2/4/8 里选），
                        #: 所以 target 必须**按倍数缩小**地给，不能直接给 sqrt(limit)：
                        #: 8192×6144 给 (4000,4000) 会算成 8192//4000=2、6144//4000=1
                        #: ⇒ scale=1 ⇒ **一张都不缩**（实测踩过）。
                        factor = max(
                            2,
                            int(math.ceil((float(pixels) / float(limit_pixels)) ** 0.5)),
                        )
                        target = (
                            max(1, int(image.size[0]) // factor),
                            max(1, int(image.size[1]) // factor),
                        )
                        image.draft("RGB", target)
                        shrunk = True
                    except Exception:  # noqa: BLE001 格式不支持 draft ⇒ 走拒绝分支
                        shrunk = False
                    try:
                        after = int(image.size[0]) * int(image.size[1])
                    except Exception:  # noqa: BLE001
                        after = pixels
                    if not shrunk or after > limit_pixels:
                        _log.warning(
                            "[N-Guard] 图片像素过多（%d > %d），拒绝解码以免内存放大；"
                            "保留原字节",
                            pixels,
                            limit_pixels,
                        )
                        return None
                    _log.info(
                        "[N-Guard] 图片像素过多（%d > %d），已按 JPEG 抽样降到 %d 像素"
                        "再归一化（避免把原图整张送审）",
                        pixels,
                        limit_pixels,
                        after,
                    )
            if getattr(image, "is_animated", False):
                image.seek(0)  # 动图取首帧
            frame = image.convert("RGBA")
            if limit > 0:
                width, height = frame.size
                longest = max(width, height)
                if longest > limit:
                    scale = limit / float(longest)
                    frame = frame.resize(
                        (max(1, int(width * scale)), max(1, int(height * scale)))
                    )
            target = str(fmt or DEFAULT_CONVERT_FORMAT).strip().lower()
            if target not in ("jpeg", "jpg", "png"):
                target = DEFAULT_CONVERT_FORMAT
            out = io.BytesIO()
            if target == "png":
                frame.save(out, format="PNG")
            else:
                # JPEG 没有透明通道：不合成白底的话，透明区域会变成黑块，
                # 模型看到的是一团黑 —— 这是真机上踩过的坑。
                background = Image.new("RGB", frame.size, (255, 255, 255))
                background.paste(frame, mask=frame.split()[-1])
                kwargs = {"quality": int(quality)} if int(quality or 0) > 0 else {}
                background.save(out, format="JPEG", **kwargs)
            return out.getvalue()
    except Exception as exc:
        _log.debug("[N-Guard] 图片归一化失败（保留原字节）：%s", type(exc).__name__)
        return None


def to_data_uri(data: Any, *, fmt: str = DEFAULT_CONVERT_FORMAT) -> str:
    """把图片字节拼成 ``data:image/...;base64,...``。

    为什么要它：视觉模型吃的是 **URL 列表**，但平台给的附件地址有时效
    （过了 ttl 就 404），而我们下载后可能已经归一化成新字节了 ——
    这时只能把字节本身带上去。旧项目验证过这条路可行，
    OpenAI 兼容端点普遍支持 data URI。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return ""
    import base64

    target = str(fmt or DEFAULT_CONVERT_FORMAT).strip().lower()
    if target == "jpg":
        target = "jpeg"
    if target not in ("jpeg", "png", "webp", "gif"):
        target = DEFAULT_CONVERT_FORMAT
    try:
        encoded = base64.b64encode(bytes(data)).decode("ascii")
    except Exception:
        return ""
    return f"data:image/{target};base64,{encoded}"
