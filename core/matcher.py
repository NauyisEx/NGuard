"""AC 自动机 —— 大词表的高效多模式匹配。

为什么需要它
------------
敏感词表可能有**几万到几十万条**。用"逐词 ``in`` 判断"的朴素做法，
每条消息要做 N 次子串扫描：10 万词 × 每条消息 = 灾难。

AC 自动机（Aho–Corasick）把匹配复杂度降到 **O(文本长度 + 命中数)**，
与词表规模**无关** —— 这是大词表唯一可行的做法。

为什么自己实现而不是装 ``pyahocorasick``
----------------------------------------
``requirements.txt`` 里多一个包，就多一份"版本不存在导致插件装不上"的风险
（本项目已经因此把依赖压到零）。纯 Python 实现约百行，构建一次常驻内存，
对本项目的量级完全够用。

构建成本与缓存
--------------
构建是 O(总词长)，相对耗时。因此调用方应当**构建一次、长期持有**，
只在词表变更时重建（见 ``infra/wordlist.py`` 的缓存失效逻辑）。
"""

from __future__ import annotations

from typing import Iterable, Iterator


class AhoCorasick:
    """多模式串匹配自动机。

    Args:
        words: 模式串集合。空串会被忽略（空串会匹配一切，是明确的 bug 来源）。
    """

    __slots__ = ("_goto", "_fail", "_out", "_size", "_built")

    def __init__(self, words: Iterable[str] = ()) -> None:
        # 用「列表 + 字典」表示稀疏的字典树：
        # 每个节点一个 dict（字符 → 子节点下标），比二维数组省内存。
        self._goto: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._out: list[list[str]] = [[]]
        self._size = 0
        for word in words:
            self.add(word)
        self._build()

    # -- 构建 ---------------------------------------------------------------

    def add(self, word: str) -> bool:
        """加入一个模式串。空串或非字符串返回 ``False``。"""
        if not isinstance(word, str):
            return False
        token = word.strip()
        if not token:
            # 空模式会匹配任意位置，属于明确的设计错误 —— 直接拒绝而不是静默接受
            return False
        node = 0
        for char in token:
            nxt = self._goto[node].get(char)
            if nxt is None:
                self._goto.append({})
                self._fail.append(0)
                self._out.append([])
                nxt = len(self._goto) - 1
                self._goto[node][char] = nxt
            node = nxt
        if token not in self._out[node]:
            self._out[node].append(token)
            self._size += 1
        self._built = False
        return True

    def build(self) -> "AhoCorasick":
        """构建失败指针。重复调用是幂等的。"""
        self._build()
        return self

    def _build(self) -> None:
        from collections import deque

        queue: deque[int] = deque()
        # 根的直接子节点：fail 指向根
        for node in self._goto[0].values():
            self._fail[node] = 0
            queue.append(node)

        while queue:
            current = queue.popleft()
            for char, child in self._goto[current].items():
                # 沿 fail 链回溯，找到有该字符转移的祖先
                fallback = self._fail[current]
                while fallback and char not in self._goto[fallback]:
                    fallback = self._fail[fallback]
                self._fail[child] = self._goto[fallback].get(char, 0)
                if self._fail[child] == child:
                    # 自环会在 search 里死循环 —— 显式杜绝
                    self._fail[child] = 0
                # 把 fail 目标的输出并入自己（后缀也是模式串的情况）
                target = self._fail[child]
                if self._out[target]:
                    self._out[child].extend(
                        word for word in self._out[target] if word not in self._out[child]
                    )
                queue.append(child)
        self._built = True

    # -- 匹配 ---------------------------------------------------------------

    def find_all(self, text: str) -> list[str]:
        """返回文本中命中的**全部**模式串（去重、保序）。"""
        seen: dict[str, None] = {}
        for word in self.iter_hits(text):
            seen.setdefault(word, None)
        return list(seen)

    def iter_hits(self, text: str) -> Iterator[str]:
        """逐个产出命中的模式串（可能重复）。"""
        if not isinstance(text, str) or not text:
            return
        if not self._built:
            self._build()
        node = 0
        for char in text:
            while node and char not in self._goto[node]:
                node = self._fail[node]
            node = self._goto[node].get(char, 0)
            for word in self._out[node]:
                yield word

    def search(self, text: str) -> str | None:
        """返回**任意一个**命中的模式串；没有则 ``None``。

        命中即返回（不构造完整列表）—— 多数调用方只关心"有没有命中"。
        """
        for word in self.iter_hits(text):
            return word
        return None

    def __contains__(self, text: object) -> bool:
        return isinstance(text, str) and self.search(text) is not None

    # -- 状态 ---------------------------------------------------------------

    @property
    def size(self) -> int:
        """模式串数量。"""
        return self._size

    @property
    def nodes(self) -> int:
        """字典树节点数（内存占用的粗略指标）。"""
        return len(self._goto)

    def __len__(self) -> int:
        return self._size

    def __bool__(self) -> bool:
        return self._size > 0
