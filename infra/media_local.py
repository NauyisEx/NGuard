"""**受限**的本地素材读取 —— AstrBot 已经下好的图，别让它白下。

为什么需要它（真机核实，不是推测）
----------------------------------
AstrBot 的 ``preprocess_stage`` 会把图片组件的地址**改写成本地文件路径**：

```python
image_path = await component.convert_to_file_path()   # 下载到 data/temp/media_image_*.jpg
component.url = image_path        # ★ url 从 https://... 变成 D:\\...\\media_image_xxx.jpg
```

而本插件的取字节端口只认 ``http(s)``（``file://`` 之类会让"下载"变成任意文件读取，
必须拒绝 —— 见 :mod:`infra.media`）。于是**地址已经是本地路径的那些图片，一张都取不到**：

```
取字节未成功：bad_scheme  →  图不进送审  →  模型只看得到文本  →  判"不违规"
```

表现就是用户说的「发的图片没被处理」。这不是模型的问题（我们用的那个模型
**支持**图像理解，官方文档已核实），而是两个组件之间的接缝。

（2026-10-15 注：这里原本写的是**具体模型名**，已按隐私要求改成中性说法。
AstrBot 自带的模型清单里查不到那个名字 ⇒ 它不是公开模型名，不该随包发出。）

安全边界（本模块存在的全部意义，逐条守住）
------------------------------------------
1. **只读允许根目录下的文件**。根目录由运行环境推导
   （见 :func:`local_roots_for` 与 ``features/image_feature._build_media``），
   **不接受任何用户可控输入**；
2. 路径先 ``realpath`` 规范化，再校验仍在根目录内 —— 挡住 ``..`` 穿越；
   包含符号链接/junction 的目标也会被规范化后落到真实位置再判断；
3. 只读**普通文件**；目录、设备、命名管道一律拒绝；
4. 沿用调用方给的大小上限（超限即拒，不"尽力读一半"）；
5. 任何一条不满足 → **明确失败码**，绝不"尽力而为"地读一个不该读的文件。

返回 ``None`` 表示"这不是一个可接受的本地路径"，调用方据此回退到原有的
``bad_scheme`` —— 保持"拒绝"这个默认姿态不变，只是**多了一条受控的通道**。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Sequence

from core.log import get_logger
from core.models import MediaResult

_log = get_logger()

#: 本地文件单次读取的分块大小（与 infra/media.py 保持一致）。
_CHUNK = 64 * 1024


def local_roots_for(data_dir: Any) -> tuple[Path, ...]:
    """从插件的 data 目录推导出**允许读取**的本地根目录。

    AstrBot 的布局是 ``<root>/data/plugins/<plugin>/data``，而它下载的图片放在
    ``<root>/data/temp``。所以反过来找那个名叫 ``data`` 的祖先，取它的 ``temp``。

    刻意**只做这一种推导**、不做可配置项：允许读哪些目录是**安全边界**，
    让它可配等于让部署者能自己凿开一个任意文件读取的口子。
    """
    try:
        path = Path(str(data_dir)).resolve()
    except Exception:
        return ()
    for parent in path.parents:
        if parent.name == "data":
            return (parent / "temp",)
    return ()


def read_local(
    url: str,
    roots: Sequence[Path],
    *,
    max_bytes: int,
) -> MediaResult | None:
    """把 ``url`` 当**本地路径**试着读回来。

    * 不是本地路径（或没有可用的白名单根目录）→ ``None``（调用方回退到 ``bad_scheme``）;
    * 是本地路径但越界 / 不可读 → 明确失败码（**不是** ``None``）——
      这样"我们认出了这是本地路径、但拒绝了它"与"这压根不是本地路径"在日志里可分。
    """
    if not roots:
        return None
    raw = str(url or "").strip()
    if not raw:
        return None
    # ``file://`` 前缀先去掉；其它 scheme（http 等）不会走到这里。
    if raw.lower().startswith("file:"):
        raw = raw[5:].lstrip("/").replace("/", os.sep) if os.sep == "\\" else raw[7:]
    candidate = Path(raw)
    # Windows 上 "D:xxx" 这种相对盘符写法不可靠，直接判为非本地路径。
    if not candidate.is_absolute():
        return None
    try:
        target = Path(os.path.realpath(candidate))
    except Exception:
        return None
    allowed = False
    for root in roots:
        try:
            real_root = Path(os.path.realpath(root))
        except Exception:
            continue
        if target == real_root:
            # 目录本身不是素材
            return MediaResult.failure("not_a_file", "目录")
        if target.is_relative_to(real_root):
            allowed = True
            break
    if not allowed:
        # 认得出是本地路径，但它不在允许的根目录里 —— 明确拒绝并留痕。
        _log.warning(
            "[N-Guard] 拒绝读取白名单之外的本地素材：%s…（根目录 %s）",
            str(target)[:60],
            " / ".join(str(r) for r in roots)[:80],
        )
        return MediaResult.failure("outside_roots", "路径不在允许的目录内")
    if not target.is_file():
        return MediaResult.failure("not_a_file", "不是普通文件")
    limit = max(1, int(max_bytes or 0))
    try:
        size = target.stat().st_size
        if size > limit:
            return MediaResult.failure("too_large", f"{size}>{limit}")
        data = bytearray()
        with target.open("rb") as handle:
            while True:
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    # 边读边长（文件在读取期间被写大）也要挡住。
                    return MediaResult.failure("too_large", f">{limit}")
    except OSError as exc:
        return MediaResult.failure("error", type(exc).__name__)
    return MediaResult.success(bytes(data))


__all__ = ["local_roots_for", "read_local"]
