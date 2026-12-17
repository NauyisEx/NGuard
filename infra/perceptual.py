"""感知哈希（pHash）—— 判断"这两张图是不是同一张"，**允许字节不同**。

为什么需要它（2026-10-04 真机事故）
----------------------------------
图片黑名单原本只存 ``sha256(图片字节)``。但 **QQ 会对图片转码**：
同一张图换不同账号上传，平台生成的是**不同字节**（不同压缩、不同存储对象），
sha256 因此**永远对不上** —— 表现为"我拉黑了，但别人发还是能发"。

实测（2026-10-04，同一张图、三个账号。**下面的哈希是脱敏示例**，
只保留"三个账号算出三个不同值"这个形状）::

    原拉黑账号  -> 3f1c0a7d91b2…   ← 与库内一致，命中
    账号 B      -> 8a52e6c47f30…   ← 对不上，放行
    账号 C      -> c04b7d1938ea…   ← 对不上，放行

而 sha256 本身没问题 —— 问题在**类别**：加密哈希要求"字节完全一致"，
对"被平台重新编码过的同一张图"从设计上就不适用。

本模块做什么
------------
先**把图糊小**（缩到 32×32 灰度）**丢掉细节**，只保留大尺度的明暗结构，
再做 DCT 取低频（16×16 = 256 位）。细节既已丢弃，
重新压缩 / 缩放 / 换格式就都改不动这串比特 —— 这正是我们想要的。

⚠️ 它与"加密哈希"**不是强弱关系，而是两类东西**：
加密哈希要雪崩效应（输入差一点、输出全变），用来做**身份**；
感知哈希**故意放弃**雪崩效应（输入差一点、输出只差一点），用来做**相似**。
所以"换个更强的哈希"解决不了这个问题，必须换类别。

参数是**实测**出来的，不是拍的（而且前两版定标都被推翻了）
--------------------------------------------------------
可复跑的脚本都在 ``_phash_lab/``。最终数字来自两处互补的测试：

**① 真实群图片**（``phash_realworld_calibration.py``，400 张实收图片，79,800 个配对）:

| 情形 | 256 位中的距离 |
| :--- | :--- |
| **不同的**两张图（1 百分位 / 中位数） | **106 / 128** |
| 距离 ≤32 的配对 | 只有 414 对，取值**只有 0 和 2** —— 全是同一张图被重复发 |

⇒ 真实数据里"同一张图"聚在 0–2，"不同图"从 106 起跳，中间是一道 **约 100 位宽的空当**。

**② 合成转码**（``phash_item_diag.py`` / ``phash_robustness_test.py``）:

| 情形 | 距离 |
| :--- | :--- |
| 现实转码：q90→q45、缩到 55%、亮度 ±10、重存 2 次、WEBP（真实图上实测） | **最大 10** |
| 极端转码：q25、缩到 30%、亮度 +25、重存 5 次 q45 | **最大 20** |
| 纯缩放（308→320 再回填） | 2–4 |
| **裁边 / 二次构图**（平移约 2% 画面） | **34–98 ⇒ 不覆盖** |

⇒ 默认阈值 **16**：覆盖全部现实转码（余量 6 位），距离"不同图"的地板还有 **90 位**。

⚠️ **裁边不在能力范围内**，这点必须讲清楚而不是假装能行：DCT 是频域表示，
画面平移一小段就等价于各频率分量**相位旋转**，中频系数会成片变号 —— 这是 DCT 类
感知哈希的固有性质（标准 pHash 同样如此）。`sha256` 当然也不覆盖。
运营含义：**裁掉一圈边框再发，黑名单会漏**，这是已知边界。

**③ 低信息量图片会被"可信闸门"挡掉**（必须知道，否则会以为参数没生效）
--------------------------------------------------------------------------
纯色块、大片纯色 + 一个矩形这类图，DCT 系数在数学上**大量恰好为 0**
（实测 255 个里有 31 个），中位数就落在 0 上，"落哪一侧"完全由浮点噪声决定：
同一张"纯色底 + 矩形"转码后距离能到 **64**，而"纯蓝"与"纯白"这两张**不同的**图
只差 **16** —— 阈值取任何值都无法同时成立。

根因是这类图丢掉直流分量后**几乎没有可比信息**，任何感知哈希都救不了。
所以 :func:`analyze` 会当场算出"自洽性距离"给调用方，超限就**拒绝感知比对、
退回 sha256、并留痕** —— 而不是给一个看起来像结论的假结果。

精度取舍（用户 2026-10-04 明确要求"精度相当高，以减少误判为目标"）
------------------------------------------------------------------
* 阈值**越小越保守**（越不容易误判，但可能漏掉转码较狠的同图）；
* 默认 **16** 已覆盖全部现实转码，且离"不同图"的地板有 90 位 —— 误判面极小；
* 本算法**只用于"命中黑名单"这一条路**，且有独立开关，
  关掉后行为完全等同改造前（只比 sha256）。

依赖
----
只用 **PIL**（本插件已在用，惰性导入）+ **标准库**的数学函数做 DCT ——
刻意**不引入 numpy**：``requirements.txt`` 明确规定必需依赖必须为空，
所以这类能力一律走"**可选增强**"：拿不到就**如实禁用并留痕**，绝不让插件起不来。

开销（实测，纯 Python）
------------------------
``analyze()`` 含 1 次解码 + 3 次 DCT：320×320 约 **7 ms**，2400×1800 约 **57 ms**
（主要是 JPEG 解码）。因此只在"开关打开 **且** 该群确实存在带感知指纹的黑名单条目"
时才计算，不在每条消息上白跑。
"""

from __future__ import annotations

import hashlib
import math
from operator import mul

from core.log import get_logger

_log = get_logger()

#: DCT 输入边长。32×32 足够保留大尺度结构，又小到能在纯 Python 里算得动。
DCT_SIDE = 32

#: 保留的低频边长 → ``SIZE × SIZE`` 位指纹。16×16 = 256 位 = 64 个十六进制字符。
KEEP_SIDE = 16

#: 指纹的十六进制字符数（``KEEP_SIDE ** 2 / 4``）。落库列宽与它对齐。
HASH_CHARS = KEEP_SIDE * KEEP_SIDE // 4

#: 默认最大汉明距离（256 位里的不同位数）。理由见模块开头的实测表：
#: 现实转码最坏 10、极端转码最坏 20、真实"不同图"的地板是 106。
#: 取 16 = 覆盖全部现实转码（余量 6 位），同时离地板还有 90 位。
DEFAULT_MAX_DISTANCE = 16

#: 自洽性探测用的邻近边长。见 :func:`analyze`。
STABILITY_SIDES = (DCT_SIDE - 1, DCT_SIDE, DCT_SIDE + 1)

#: 自洽性距离超过它 → 该图的指纹被判为"不稳"，放弃感知比对（退回 sha256）。
DEFAULT_MAX_UNSTABLE = 6

#: 可用性只在首次调用时探测一次，避免每张图都 try-import。
_AVAILABLE: bool | None = None

#: 不可用告警只打一次（否则每张图刷一条）。
_warned = False

#: 预计算的 DCT 余弦表，按边长缓存：``_COS[side][频率][位置]``。
#: 只在首次用到某个边长时算一遍 —— 它只与分辨率有关，与图片无关。
_COS: dict[int, list[list[float]]] = {}


def _cos_table(side: int) -> list[list[float]]:
    """构造 ``cos(π·(2j+1)·i / 2N)`` 表（i∈[0,KEEP_SIDE), j∈[0,side)）。

    索引含义是 ``[频率][位置]`` —— 写反会得到转置指纹，见 :func:`_phash_from_pixels`。
    """
    table = _COS.get(side)
    if table is None:
        freq = min(KEEP_SIDE, side)
        table = [
            [math.cos(math.pi * (2 * pos + 1) * i / (2 * side)) for pos in range(side)]
            for i in range(freq)
        ]
        _COS[side] = table
    return table


def _probe() -> bool:
    """探测 PIL 是否可用。**只在首次调用时执行**，结果缓存。"""
    global _AVAILABLE, _warned
    if _AVAILABLE is not None:
        return _AVAILABLE
    try:
        from PIL import Image  # noqa: F401

        _AVAILABLE = True
    except Exception as exc:
        _AVAILABLE = False
        if not _warned:
            _warned = True
            # 必须留痕：不然"开了开关却没效果"会变成又一个查不出来的静默失效。
            _log.warning(
                "[N-Guard] 感知哈希不可用（缺少 PIL，%s）—— 图片黑名单将只做 sha256 精确比对。"
                "这会让「同一张图换账号上传」匹配不上。装 Pillow 后重启即可启用。",
                type(exc).__name__,
            )
    return _AVAILABLE


def available() -> bool:
    """感知哈希能力是否可用（供启动自检与面板展示）。"""
    return _probe()


def compute(data: bytes) -> str:
    """算出图片的感知哈希；**不可用或失败时返回空串**（绝不影响主流程）。

    返回 ``HASH_CHARS`` 个十六进制字符（默认 256 位 → 64 字符）。

    若还需要知道"这个指纹稳不稳"，请用 :func:`analyze` —— 它一次解码同时
    把两件事都算出来，比先 `compute` 再探一次省一半工作。
    """
    return analyze(data)[0]


def analyze(data: bytes) -> tuple[str, int]:
    """一次解码，同时给出 ``(指纹, 自洽性距离)``。

    自洽性距离 = 同一张图在 31/32/33 三种邻近缩放下的三份指纹之间的**最大**
    汉明距离。它是"这个指纹经不经得起转码"的**当场可测**的代理量：

    * 距离小 → 低频结构"结实"，位不是悬在中位数上，转码后大概率仍稳；
    * 距离大 → 这些位本来就贴在中位数附近，任何微小改动都会翻一批 →
      该图的感知指纹**不可信**，调用方应放弃感知比对、退回 sha256 并留痕。

    为什么需要它（2026-10-04 实测）
    ------------------------------
    纯色块 / 大片纯色+矩形 这类**低信息量**图片，DCT 系数几乎全是 0，
    中位数就落在 0 上，二值化结果由**浮点噪声**决定。实测同一张
    "纯色背景 + 一个矩形"转码后距离能到 **64**，而两张**不同的**图
    （纯色块 vs 纯白）之间只差 **16** —— 阈值取任何值都无法同时成立。
    根因是这类图丢了直流分量后几乎没有可比信息，任何感知哈希都救不了，
    唯一诚实的做法是**认出来并拒绝比对**，而不是给个假结果。

    返回的指纹不可用时为空串，此时自洽性距离恒为 0（无意义，调用方看指纹即可）。
    """
    if not data or not _probe():
        return "", 0
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            # 统一转灰度：先转灰度可省一次重采样，且避免调色板 / CMYK 等模式
            # 在 resize 时行为不一致。**只解码与转灰度一次**，三种缩放共用它。
            gray = img.convert("L")
            hashes: list[str] = []
            for side in STABILITY_SIDES:
                small = gray.resize((side, side), Image.LANCZOS)
                # ``tobytes()`` 而不是 ``getdata()``：对 "L" 模式两者值完全相同
                # （每像素一字节、行优先），但 ``getdata`` 已被 Pillow 弃用
                # （计划 Pillow 14 移除），且 ``tobytes`` 快一截。
                hashes.append(_phash_from_pixels(list(small.tobytes()), side))
    except Exception as exc:
        # 单张图算不出指纹不该影响审核 —— 但要留痕，否则"这张图为什么没进黑名单"
        # 会查不出来。
        _log.info("[N-Guard] 感知哈希计算失败（%s），该图按无指纹处理", type(exc).__name__)
        return "", 0

    try:
        pair = STABILITY_SIDES.index(DCT_SIDE)
        return hashes[pair], _stability(hashes)
    except Exception as exc:
        _log.warning("[N-Guard] 感知哈希变换失败（%s）", type(exc).__name__)
        return "", 0


def _stability(hashes: list[str]) -> int:
    """三份指纹之间的最大两两汉明距离（都不可解析时返回 0）。"""
    worst = 0
    for i in range(len(hashes)):
        for j in range(i + 1, len(hashes)):
            worst = max(worst, distance(hashes[i], hashes[j]))
    return 0 if worst >= (1 << 30) else worst


def _phash_from_pixels(pixels: list[int], side: int = DCT_SIDE) -> str:
    """对 ``side²`` 个灰度值做 DCT，取左上 ``KEEP_SIDE²`` 的低频并二值化。

    分离性：二维 DCT 可拆成两趟一维 DCT（等价于 ``C @ A @ C.T``）。
    实现是"先纵向、后横向"，但⚠️**这个顺序其实无所谓**——
    ``(C @ A) @ C.T`` 与 ``C @ (A @ C.T)`` 由矩阵乘法结合律恒等
    （2026-10-04 曾误诊为"顺序颠倒导致转置"，是错的，特此记下免得再踩）。

    ⚠️ **真正会出错的是余弦表的索引含义**：``_cos_table`` 用 ``[频率][位置]``
    （``cos(π(2j+1)i/2N)``，i 为频率、j 为位置），即标准的 DCT-II 矩阵 ``C``，
    算出 ``C @ A @ C.T``。若误写成 ``[位置][频率]`` 则得到 ``C.T``，
    结果变成 ``C.T @ A @ C = (C @ A @ C.T).T``——整张指纹被**转置**。
    后果很隐蔽：它是一条**固定的位位置置换**，单看毫无异常，
    与标准实现的逐位差异却很大（实测同一张图能到 124）。
    好消息是**固定置换不改变任意两图的汉明距离**，所以即便历史数据用了
    其中一种，阈值依然适用；但为了能"逐位对拍"避免再被这种隐形差异误导，
    本实现与 ``_phash_lab/*`` 已统一为标准形式——由
    ``_phash_lab/verify_impl.py`` 逐位守着。
    """
    cos = _cos_table(side)
    n = side
    k = len(cos)
    if k < KEEP_SIDE:
        # 不变式：边长必须 ≥ KEEP_SIDE，否则保留的低频块变小、指纹位数随之漂移，
        # 出来的是**长度不对**的串（``is_valid`` 会判假），不能让这种串流出去。
        # 实际到达这里的 ``side`` 只有 STABILITY_SIDES（31/32/33）与 DCT_SIDE，
        # 全都满足；这道判断是防止未来有人调小 DCT_SIDE 时悄悄产出坏指纹。
        return ""

    # 热路径：这里每张图要跑 3 遍（自洽性探测），所以刻意用 ``map(mul, ...)``
    # 让点积落在 C 层，而不是在生成器里做下标运算 —— 实测快一个数量级。
    rows = [pixels[y * n : (y + 1) * n] for y in range(n)]
    cols = list(zip(*rows))          # cols[x] = 第 x 列（长度 n）

    # 第一趟：**纵向** DCT（对每一列，沿 y 求和）→ temp[i][x]
    temp = [[sum(map(mul, ci, col)) for col in cols] for ci in cos]

    # 第二趟：**横向** DCT（对 temp 的每一行，沿 x 求和）→ coeffs[i*KEEP_SIDE+j]
    coeffs = [v for row in temp for v in (sum(map(mul, cj, row)) for cj in cos)]

    # 丢掉直流分量（第 0 个），它只代表整体亮度 —— 保留它会让"亮一点"就改变
    # 指纹，而亮度变化恰恰是平台转码常做的事（实测亮度 ±25 必须仍判为同一张）。
    rest = coeffs[1:]
    if not rest:
        return ""
    median = sorted(rest)[len(rest) // 2]
    bits = 0
    for value in rest:
        bits = (bits << 1) | (1 if value > median else 0)
    # 定宽输出：``rest`` 恒有 ``KEEP_SIDE²-1`` 位，十六进制格式化时**高位补零**，
    # 因此所有探测尺寸下的指纹布局完全一致，可以逐位对拍。
    #
    # 两处**试过但不能要**的写法，记在这里免得再走一遍：
    # * ``bits << 1`` 去"对齐位宽"——那是平移不是置换，会让与参考实现的对拍
    #   变成约 128 位的随机差异（同实现内部的距离不受影响）。
    # * 给中位数加"死区"（把与中位数分不出大小的系数统一记 0）——看似能消除
    #   浮点并列，实则**有害**：低信息量图（纯色/纯色+矩形）的系数在数学上
    #   **恰好为 0**（实测 255 个里有 31 个），加死区后它们的指纹会**全部塌缩
    #   成全零**，于是"纯蓝"与"纯白"的距离变成 0（误判），而自洽性探测也同时
    #   变成 0 → 闸门反倒判它"可信"、把最该挡的图放进来。这类图必须靠
    #   :func:`analyze` 的自洽性探测挡掉，不能靠改二值化。
    return f"{bits:0{HASH_CHARS}x}"


def distance(left: str, right: str) -> int:
    """两个指纹的**汉明距离**（不同的位数）。任一不可解析时返回一个大数。

    返回大数（而不是 0）是刻意的：调用方用"距离 ≤ 阈值"判定命中，
    返回 0 会把"算不出来"变成"完全一致" —— 那是**危险的误判方向**。
    """
    a = _as_int(left)
    b = _as_int(right)
    if a is None or b is None:
        return 1 << 30
    return (a ^ b).bit_count()


def _as_int(value: str) -> int | None:
    token = str(value or "").strip().lower()
    if not token or len(token) > HASH_CHARS:
        return None
    try:
        return int(token, 16)
    except ValueError:
        return None


def is_valid(value: str) -> bool:
    """是不是一个格式正确的感知哈希（长度与字符都对）。"""
    token = str(value or "").strip().lower()
    return len(token) == HASH_CHARS and _as_int(token) is not None


def digest_of(data: bytes) -> str:
    """图片字节的 sha256（精确指纹）。放在这里是为了让两个指纹并排出现，
    提醒调用方"它们是**并列**的两种指纹，不是一个的前置"。"""
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "DEFAULT_MAX_DISTANCE",
    "DEFAULT_MAX_UNSTABLE",
    "DCT_SIDE",
    "HASH_CHARS",
    "KEEP_SIDE",
    "STABILITY_SIDES",
    "analyze",
    "available",
    "compute",
    "digest_of",
    "distance",
    "is_valid",
]
