"""词表匹配的**归一档位** —— 全项目唯一出处。

为什么要有档位
--------------
"配了却不命中"是词表功能最常见的抱怨，而根因几乎都是**写法差异**：

* 简体 / 繁体：词表写 ``广告``、群里发 ``廣告``；
* 插入杂字符：``广-告``、``广 告``、``广a告``、``广1告``、``广·告``；
* 数字写法：词表写 ``20元``、群里发 ``二十元``（或反过来）。

挡这些**不是**为了"更宽松"，而是因为它们是**绕过手法**：只要能在字与字之间塞进
任意东西就躲开匹配，那词表就形同虚设。所以默认档位取**最严的一档（3）**。

档位定义（单调：档位越高，命中集合只增不减 —— 由测试断言）
----------------------------------------------------------
====  ==================================  ==============================
档位  名称                                新增能力
====  ==================================  ==============================
0     严格（原样包含）                    只有 NFKC + 大小写 + 空白折叠
1     去噪（忽略符号·空格·字母·数字）      字与字之间插入任何非汉字都能命中
2     去噪 + 繁简归一                      ``廣告`` ⇄ ``广告``
3     去噪 + 繁简归一 + 数字互换           ``二十元`` ⇄ ``20元``（推荐/默认）
====  ==================================  ==============================

两条通道（**为什么不是一条**）
------------------------------
``去噪`` 会把**字母和数字删掉**，这样才能挡住 ``广a告`` / ``广1告``。但删掉字母后
英文词条（``porn``）会被删成空串 —— 所以匹配分两条通道，**互不污染**：

* **严格通道**：两侧都只做 :func:`fold`（保留字母/数字/空格），英文词条只走这里；
* **去噪通道**：只收"去掉空格后**全是汉字**"的词条，两侧都做 :func:`denoise`；
* **数字通道**：只收"含数字或中文数字、且不含字母"的词条，两侧都做
  :func:`numeric_text`（保留汉字+数字，删掉字母/符号，中文数字折成阿拉伯数字）。

:func:`fuzzy_cjk_word` / :func:`numeric_word` 决定"某个词条能不能进那条通道"，
判据写在函数里 —— **不收**比"收了但判宽"安全：``广告abc`` 若退化成 ``广告``
就会把只有 ``广告`` 的正常发言也判成命中。

⚠️ 已知取舍（如实写在文档里，不假装没有）
------------------------------------------
* 中文数字**只在连续 ≥2 个数字字**时才折（``二十`` ⇒ 20），单个 ``一``/``十``
  不折 —— ``一起``/``十分``/``万一`` 这些是日常词，折了会把误报放大到不可用；
* 因此 ``10`` 与单字 ``十`` **不互相命中**（差一档，可接受）；
* 无单位连写（``二〇二四`` ⇒ 2024）只在**含 〇/零 或长度 ≥3** 时启用，
  ``三五`` 这种"约数"不折，避免给 ``35`` 凭空造命中；
* 繁简表不是全量 OpenCC（见 :mod:`core.zh_variants`），漏字靠
  ``data/zh_variants.txt`` 补，且**漏字是可见的**（``zh_variants.coverage_gaps``）。
"""

from __future__ import annotations

from typing import Iterable, Mapping

from . import zh_variants
from .validator import normalize_for_match

# ---------------------------------------------------------------------------
# 档位
# ---------------------------------------------------------------------------

LEVEL_STRICT = 0
LEVEL_DENOISE = 1
LEVEL_VARIANT = 2
LEVEL_NUMERIC = 3

DEFAULT_LEVEL = LEVEL_NUMERIC
MAX_LEVEL = LEVEL_NUMERIC

#: 面板下拉的文案（下标即档位值；顺序就是"由严到松"）。
LABELS: tuple[str, ...] = (
    "0 严格：只做全角/大小写/空白归一（不挡插字）",
    "1 去噪：字与字之间插符号·空格·字母·数字也能命中",
    "2 去噪 + 繁简归一：廣告 与 广告 视为同一个词",
    "3 去噪 + 繁简 + 数字：二十元 与 20元 视为同一个词（推荐）",
)


def level_of(value: object, default: int = DEFAULT_LEVEL) -> int:
    """把配置值折成合法档位。非法值 ⇒ ``default``（**不静默**：由调用方告警）。"""
    if isinstance(value, bool):
        return int(default)
    result: int | None = None
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and float(value).is_integer():
        result = int(value)
    elif isinstance(value, str):
        try:
            result = int(value.strip())
        except (TypeError, ValueError):
            result = None
    if result is None:
        return int(default)
    if result < LEVEL_STRICT:
        return LEVEL_STRICT
    if result > MAX_LEVEL:
        return MAX_LEVEL
    return result


def level_label(level: object) -> str:
    """档位的中文名（播报/面板用；越界也给出可读结果）。"""
    value = level_of(level)
    return LABELS[value]


# ---------------------------------------------------------------------------
# 汉字判定
# ---------------------------------------------------------------------------

#: 汉字范围：基本区 + 兼容表意文字（兼容区里放的是"看起来一样的异体"，
#: 归一后常常落到基本区，保留它比删掉安全 —— 删掉等于把字吃了）。
_CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))


def is_cjk(ch: str) -> bool:
    if len(ch) != 1:
        return False
    code = ord(ch)
    for low, high in _CJK_RANGES:
        if low <= code <= high:
            return True
    return False


# ---------------------------------------------------------------------------
# 繁简表（一次构建，长期持有）
# ---------------------------------------------------------------------------

_DEFAULT_TABLE: dict[str, str] | None = None


def builtin_table() -> dict[str, str]:
    """内置繁简表（模块级缓存）。返回**只读用途**的同一份 dict，不要改它。"""
    global _DEFAULT_TABLE
    if _DEFAULT_TABLE is None:
        _DEFAULT_TABLE = zh_variants.merge(None)
    return _DEFAULT_TABLE


def build_table(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """内置 + 用户表。``extra`` 为空时返回内置缓存本身（不拷贝）。"""
    if not extra:
        return builtin_table()
    return zh_variants.merge(dict(extra))


def apply_variants(text: str, table: Mapping[str, str] | None = None) -> str:
    """逐字折成简体（表里没有的字原样保留）。"""
    if not text:
        return text
    mapping = table if table is not None else builtin_table()
    return "".join(mapping.get(ch, ch) for ch in text)


# ---------------------------------------------------------------------------
# 严格通道：fold
# ---------------------------------------------------------------------------


def fold(text: object, level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None) -> str:
    """严格通道的归一：NFKC（全角折半角）→ 大小写折叠 → 空白折叠（→ 繁简）。

    ★ 档位 0 的行为与历史口径 ``core.validator.normalize_for_match``
    **逐字一致**（NFKC + casefold + 空白折叠），改这里等于改所有命中判定，
    所以 ``tests/test_wordlist_fuzzy.py`` 有一条"档位 0 == 旧口径"的对照断言。
    """
    # ★ 档位 0 直接**调用**旧口径，而不是在这里再抄一遍：
    # 抄一遍就会有"两份实现各自演化"，而漂移的表现是"某处命中、另一处不命中"。
    folded = normalize_for_match(text) if isinstance(text, str) else ""
    if folded and level_of(level) >= LEVEL_VARIANT:
        folded = apply_variants(folded, table)
    return folded


# ---------------------------------------------------------------------------
# 去噪通道：denoise
# ---------------------------------------------------------------------------


def denoise(text: object, level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None) -> str:
    """去噪通道：只留汉字（字母/数字/符号/空白/emoji 全部删掉）。

    删干净是**故意**的 —— ``广a告`` / ``广1告`` / ``广-告`` / ``广 告`` 都要落到
    ``广告``。代价是英文词条在这里会被删空，所以英文词条只走严格通道。
    """
    return "".join(ch for ch in fold(text, level, table) if is_cjk(ch))


def fuzzy_cjk_word(
    word: object, level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None
) -> str:
    """词条能否进**去噪通道**；能则返回它的去噪形态，不能则返回 ``""``。

    判据：fold 之后**不含任何字母或数字**（标点/符号允许，会被去噪掉）。

    * 不收 ``广告abc`` / ``广告2.0`` —— 它们会退化成 ``广告`` 而过度命中
      （"只说了广告"的正常发言被判成命中，这才是误报灾难）；
    * 允许 ``广告·代发`` —— 中间的标点本来就是噪声，去掉后仍是同一个词。
    """
    if level_of(level) < LEVEL_DENOISE:
        return ""
    folded = fold(word, level, table)
    if not folded:
        return ""
    for ch in folded:
        if ch.isspace() or is_cjk(ch):
            continue
        if ch.isalnum():
            # 字母 / 数字：收了就会退化成"纯汉字形态"而过宽
            return ""
        # 其它（标点/符号/emoji）：忽略，交给 denoise 处理
    return denoise(folded, level, table)


# ---------------------------------------------------------------------------
# 数字通道
# ---------------------------------------------------------------------------

#: 中文数字字面量（含大写金额写法 —— 诈骗场景很常见）。
NUMERAL_CHARS = "零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟"

_DIGIT_VALUE = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "贰": 2,
    "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6,
    "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_UNIT_VALUE = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_BIG_VALUE = {"万": 10**4, "亿": 10**8}
_ZERO_CHARS = "零〇"

#: 单个中文数字字**不折**：``一起``/``十分``/``万一`` 是日常词，折了全是误报。
MIN_NUMERAL_RUN = 2
#: 无单位连写（``二〇二四``）的启用条件：含 〇/零，或长度 ≥ 此值。
MIN_CONCAT_RUN = 3


def parse_numeral(run: str) -> int | None:
    """把一段中文数字读成整数；**读不出来返回 ``None``**（绝不猜）。"""
    if not run:
        return None
    if any(ch in _UNIT_VALUE or ch in _BIG_VALUE for ch in run):
        total = 0
        section = 0
        number = 0
        for ch in run:
            if ch in _DIGIT_VALUE:
                number = _DIGIT_VALUE[ch]
            elif ch in _UNIT_VALUE:
                unit = _UNIT_VALUE[ch]
                # 「十五」= 15：十前面没有数字时按 1 算
                section += (number or 1) * unit
                number = 0
            elif ch in _BIG_VALUE:
                section = (section + number) * _BIG_VALUE[ch]
                total += section
                section = 0
                number = 0
            else:
                return None
        return total + section + number
    # 无单位：只有当它看起来**真是一个数**时才连写，否则「三五」会被读成 35
    if len(run) < MIN_CONCAT_RUN and not any(ch in _ZERO_CHARS for ch in run):
        return None
    digits: list[str] = []
    for ch in run:
        value = _DIGIT_VALUE.get(ch)
        if value is None:
            return None
        digits.append(str(value))
    return int("".join(digits))


def numeric_fold(text: str) -> str:
    """把文本里的中文数字段折成阿拉伯数字（段内连续 ≥2 个数字字才折）。"""
    if not text:
        return text
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch not in NUMERAL_CHARS:
            out.append(ch)
            index += 1
            continue
        end = index
        while end < length and text[end] in NUMERAL_CHARS:
            end += 1
        run = text[index:end]
        value = parse_numeral(run) if len(run) >= MIN_NUMERAL_RUN else None
        out.append(str(value) if value is not None and value >= 0 else run)
        index = end
    return "".join(out)


def _keep_cjk_and_digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit() or is_cjk(ch))


def numeric_text(
    text: object, level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None
) -> str:
    """数字通道的文本形态：留汉字 + 阿拉伯数字，删掉其余，再折中文数字。

    ``20元`` / ``二十元`` / ``2 0 元`` / ``2a0元`` 全部落到 ``20元``。
    """
    folded = fold(text, level, table)
    return numeric_fold(_keep_cjk_and_digits(folded))


def numeric_word(
    word: object, level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None
) -> str:
    """词条能否进**数字通道**；能则返回它的数字形态，不能则返回 ``""``。

    判据：fold 后**不含任何字母**、且**至少含一个阿拉伯数字或中文数字**、
    去空格后长度 ≥2。``广告abc20`` 这类混字母的词条直接不收。
    """
    if level_of(level) < LEVEL_NUMERIC:
        return ""
    folded = fold(word, level, table)
    if not folded:
        return ""
    has_number = False
    for ch in folded:
        if ch.isspace():
            continue
        if ch.isdigit():
            has_number = True
            continue
        if ch.isalpha() and not is_cjk(ch):
            # 拉丁字母 / 其它文字：收了会让「广告abc20」退化成「20」而过度命中
            return ""
        if ch in NUMERAL_CHARS:
            has_number = True
            continue
        if not is_cjk(ch):
            # 标点符号：词条里带标点就别进数字通道（严格通道已覆盖原样写法）
            return ""
    if not has_number:
        return ""
    token = _keep_cjk_and_digits(folded.replace(" ", ""))
    if len(token) < 2:
        return ""
    return numeric_fold(token)


# ---------------------------------------------------------------------------
# 一次性把一批词条分到三条通道
# ---------------------------------------------------------------------------


def split_words(
    words: Iterable[object], level: object = DEFAULT_LEVEL, table: Mapping[str, str] | None = None
) -> dict[str, object]:
    """把词条分通道。

    Returns:
        ``{"level", "strict": [词], "cjk": {去噪形态: 原词}, "numeric": {数字形态: 原词},
        "empty": 归一后为空的条数, "symbol": 只剩符号的条数, "dup": 去重掉的条数}``

    ★ ``cjk`` / ``numeric`` 是 **形态 → 原词** 的反查表：命中要报的是
    "词表里的哪一条命中"，不是"哪个归一形态命中"（后者用户看不懂）。

    ★ **纯符号词条会被丢掉并计数**：``，`` 归一后是 ``,``，留着它等于
    "凡含逗号的消息全命中" —— 一个手滑的标点行就能把整张表变成通配符。
    """
    current = level_of(level)
    strict: list[str] = []
    seen: set[str] = set()
    cjk: dict[str, str] = {}
    numeric: dict[str, str] = {}
    empty = 0
    symbol = 0
    dup = 0
    for word in words or ():
        folded = fold(word, current, table)
        if not folded:
            empty += 1
            continue
        if not any(is_cjk(ch) or ch.isalnum() for ch in folded):
            symbol += 1
            continue
        if folded in seen:
            dup += 1
            continue
        seen.add(folded)
        strict.append(folded)
        shape = fuzzy_cjk_word(folded, current, table)
        if shape:
            cjk.setdefault(shape, folded)
        shape = numeric_word(folded, current, table)
        if shape:
            numeric.setdefault(shape, folded)
    return {
        "level": current,
        "strict": strict,
        "cjk": cjk,
        "numeric": numeric,
        "empty": empty,
        "symbol": symbol,
        "dup": dup,
    }


__all__ = [
    "DEFAULT_LEVEL",
    "LABELS",
    "LEVEL_DENOISE",
    "LEVEL_NUMERIC",
    "LEVEL_STRICT",
    "LEVEL_VARIANT",
    "MAX_LEVEL",
    "NUMERAL_CHARS",
    "apply_variants",
    "build_table",
    "builtin_table",
    "denoise",
    "fold",
    "fuzzy_cjk_word",
    "is_cjk",
    "level_label",
    "level_of",
    "numeric_fold",
    "numeric_text",
    "numeric_word",
    "parse_numeral",
    "split_words",
]
