#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v0.67.3 一次性改造：把「保姆上限」降级成「建议值」，并清掉运行期静默钳制。

背景（用户原话，2026-10-21）
---------------------------
> 我当然知道 8K 或 16K 模型上下文会超限，但我用的模型是百万上下文的，凭什么不让我增加呢？
> 任何参数都要可以改，不允许硬编码，不允许写死。
> 用户填什么是用户的意愿，可以给警告，但不要拦着用户。

判据：一个上限该不该硬拦，看**这个数由谁说了算**
------------------------------------------------
* **语义上限**（``bound_kind = semantic``）——超出这个数在物理/语义上**没有意义**，
  比如严重度是 0–10 的刻度、JPEG 质量是 0–100 的百分比、TCP 端口是 1–65535。
  这类保留 ``max``，仍然拦，而且必须在 schema 里显式标注（门禁 ⓪k 会查）。
* **保姆上限** —— 只有在"替用户拍数字"时才是对的：单条送审多少字、超时几秒、
  缓存多少条……正确值取决于**用户的模型上下文和机器**。这类改成 ``recommend_max``：
  面板显示成"建议"，超出只提醒、照存。

本脚本做三件事（都不改逻辑，只改上限的**性质**）
------------------------------------------------
1. ``_conf_schema.json``：保姆项的 ``max`` → ``recommend_max``，``max_note`` → ``recommend_note``；
   语义项保留 ``max`` 并补 ``"bound_kind": "semantic"``；
2. 运行期 ``settings.get_*(..., maximum=N)``：保姆项的 ``maximum=`` **整段删掉**
   （否则面板放行、运行期仍静默钳住 —— 那正是用户遇到的那个 bug）；
3. 守卫：JSON 必须仍能解析、字段数不变、CRLF 不变、只动了预期的行。

用法：``python tools/_apply_v0673_advice.py [--check]``（``--check`` 只报告不写盘）
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
SCHEMA = PLUGIN / "features" / "settings_schema.json"

#: 保留硬上限的字段 —— 超出这些数在语义上**没有意义**，不是"插件替用户拍数字"。
#: 新增一项时必须能一句话说清"为什么超了就没意义"，否则它该进 recommend_max。
SEMANTIC: dict[str, str] = {
    "min_severity": "严重度是 0–10 的刻度，插件内部按这个刻度比较",
    "advanced.severity_regex": "同上：严重度刻度 0–10",
    "advanced.severity_image_black": "同上：严重度刻度 0–10",
    "advanced.judge_severity_min": "模型只能给 0–10 的严重度",
    "advanced.judge_severity_max": "模型只能给 0–10 的严重度",
    "vision_convert_quality": "JPEG 质量是百分比，>100 无意义",
    "notify_smtp_port": "TCP 端口只有 1–65535",
    "advanced.dedup_fingerprint_len": "指纹取自 sha256 十六进制串，最长 64 位",
    "advanced.wordlist_match_level": "匹配级别只有 0/1/2/3 四档，>3 与 3 等价",
    "advanced.image_phash_max_distance": "汉明距离上限；≥64 就等于「永不相似」，再大没有新效果",
}

FIELD_LINE = re.compile(r'^( +)"([A-Za-z0-9_]+)": \{\s*$')
PROP_LINE = re.compile(r'^( +)"([a-z_0-9]+)": (.*)$')


def _numeric_fields(data: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}

    def walk(node: object, prefix: str = "") -> None:
        if not isinstance(node, dict):
            return
        items = node.get("items")
        if isinstance(items, dict):
            for key, value in items.items():
                walk(value, f"{prefix}{key}.")
            return
        if node.get("type") in ("int", "float"):
            out[prefix[:-1]] = node

    for key, value in data.items():
        walk(value, f"{key}.")
    return out


def transform_schema(check_only: bool) -> int:
    raw = SCHEMA.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        print("× _conf_schema.json 带 BOM，先修 BOM 再来")
        return 2
    text = raw.decode("utf-8")
    crlf = text.count("\r\n")
    if crlf != text.count("\n"):
        print(f"× 不是纯 CRLF（CRLF {crlf} / 总换行 {text.count(chr(10))}），先修换行再来")
        return 2
    lines = text.split("\r\n")
    before = json.loads(text)
    fields = _numeric_fields(before)
    #: 短名 → 点分键。只在**唯一**时建立映射，重名一律不猜（宁可失手报错，不许改错块）。
    by_short: dict[str, str] = {}
    dup: set[str] = set()
    for dotted in fields:
        short = dotted.split(".")[-1]
        if short in by_short:
            dup.add(short)
        by_short[short] = dotted
    for short in dup:
        by_short.pop(short, None)

    out: list[str] = []
    current = ""
    depth = 0
    seen: set[str] = set()
    touched: list[str] = []
    for line in lines:
        hit = FIELD_LINE.match(line)
        if hit:
            #: 只认**确实是个数值字段**的名字；`items` 这类容器键一律跳过
            #: （否则会把容器的属性行当成字段属性改掉）。
            if hit.group(2) not in by_short:
                current, depth = "", 0
                out.append(line)
                continue
            current = hit.group(2)
            depth = len(hit.group(1))
            if current in seen:
                print(f"× 字段名重复：{current!r} —— 按名字定位会改错块，脚本拒绝继续")
                return 2
            seen.add(current)
            out.append(line)
            continue
        prop = PROP_LINE.match(line)
        #: 只认**本字段自己的**属性行（缩进 = 字段缩进 + 2）；更深的属于嵌套子结构。
        if not (prop and current and len(prop.group(1)) == depth + 2):
            out.append(line)
            continue
        name, rest = prop.group(2), prop.group(3)
        indent = prop.group(1)
        dotted = by_short.get(current, "")
        if name == "max" and dotted:
            value = rest.rstrip(",")
            if dotted in SEMANTIC:
                out.append(line if rest.endswith(",") else line + ",")
                out.append(f'{indent}"bound_kind": "semantic",')
                out.append(
                    f'{indent}"bound_note": '
                    + json.dumps(SEMANTIC[dotted], ensure_ascii=False) + ","
                )
            else:
                out.append(f'{indent}"recommend_max": {value},')
                touched.append(f"{dotted}.max->recommend_max")
            continue
        if name == "max_note":
            out.append(f'{indent}"recommend_note": {rest}')
            continue
        out.append(line)

    new_text = "\r\n".join(out)
    after = json.loads(new_text)
    fields_after = _numeric_fields(after)
    if len(fields_after) != len(fields):
        print(f"× 字段数变了：{len(fields)} -> {len(fields_after)}")
        return 2
    if new_text.startswith("\ufeff"):
        #: ⚠️ 只查**开头**。schema 里有一个刻意放进默认值的不可见字符清单，
        #: 里面本来就含 U+FEFF（那是数据，不是 BOM）—— 全篇查会误报。
        print("× 结果开头出现了 BOM")
        return 2
    if new_text.count("\r\n") != new_text.count("\n"):
        print("× 结果不再是纯 CRLF")
        return 2

    # 复查：预期该变的都变了，且**没有**哪个 numeric 字段两头落空
    missing = [
        k for k, spec in fields_after.items()
        if spec.get("max") is None and spec.get("recommend_max") is None
    ]
    if missing:
        print(f"× 这些数值项既没硬上限也没建议值：{missing}")
        return 2
    still_hard = sorted(k for k, s in fields_after.items() if s.get("max") is not None)
    untagged = [k for k in still_hard if fields_after[k].get("bound_kind") != "semantic"]
    if untagged:
        print(f"× 这些项还留着硬上限但没标语义理由：{untagged}")
        return 2

    print(f"  数值项 {len(fields_after)} 个：硬上限 {len(still_hard)} / 建议值 "
          f"{len(fields_after) - len(still_hard)} 个")
    print(f"  改写 {len(touched)} 处 max -> recommend_max")
    if check_only:
        print("  （--check：未写盘）")
        return 0
    SCHEMA.write_bytes(new_text.encode("utf-8"))
    print("  ✅ 已写回 _conf_schema.json（纯 CRLF、无 BOM、JSON 可解析）")
    return 0


def _owner_of(fields: dict[str, dict], short: str, _prop: re.Match) -> str:
    """短名 → 点分键（只用短名反查，遇到同名多义就直接放弃，不去猜）。"""
    hits = [k for k in fields if k.split(".")[-1] == short]
    return hits[0] if len(hits) == 1 else ""


# ---------------------------------------------------------------------------
# 运行期钳制：把保姆项的 maximum= 整段删掉
# ---------------------------------------------------------------------------

CALL_TAIL = re.compile(r"maximum\s*=\s*")


def _match_paren(text: str, start: int) -> int:
    """从 ``text[start] == '('`` 起找配对的右括号，跳过字符串与注释里的括号。"""
    depth = 0
    i = start
    quote = ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def strip_runtime_caps(advice_keys: set[str], check_only: bool) -> int:
    """按 ``core/keys.py`` 的常量名 → 点分键，删掉保姆项的 ``maximum=`` 实参。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_ng_keys", PLUGIN / "core" / "keys.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    const = {
        n: getattr(mod, n) for n in dir(mod)
        if n.isupper() and isinstance(getattr(mod, n), str)
    }
    advice_consts = {n for n, v in const.items() if v in advice_keys}

    changed_files = 0
    removed = 0
    for py in sorted(PLUGIN.rglob("*.py")):
        rel = py.relative_to(PLUGIN).as_posix()
        if "__pycache__" in rel or rel.startswith("tools/_apply_v0673"):
            continue
        text = py.read_bytes().decode("utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"
        new = text
        for name in sorted(advice_consts):
            pos = 0
            while True:
                pos = new.find(f"keys.{name}", pos)
                if pos < 0:
                    break
                #: ⚠️ 必须**往前**找调用括号。`settings.get_int(keys.X, …)` 里 `(` 在
                #: `keys.` **前面**；往后找会命中"下一个字段的调用"，于是删掉别人的
                #: `maximum=`（v0.67.3 第一版就这么把 `vision_convert_quality` 的语义上限
                #: 当成 `vision_convert_max_side` 的保姆上限删掉了 —— 靠逐行 diff 抓到）。
                open_at = new.rfind("(", 0, pos)
                if open_at < 0:
                    break
                close_at = _match_paren(new, open_at)
                if close_at < pos:
                    break
                hit = CALL_TAIL.search(new, pos, close_at)
                if not hit:
                    pos = close_at
                    continue
                # maximum= 的值结尾：到本层的逗号 / 右括号为止
                depth = 0
                j = hit.end()
                while j < close_at:
                    ch = new[j]
                    if ch in "([{":
                        depth += 1
                    elif ch in ")]}":
                        if depth == 0:
                            break
                        depth -= 1
                    elif ch == "," and depth == 0:
                        break
                    j += 1
                #: 删「前面的逗号 + 这一段」，**不删后面的逗号** ——
                #: 这样 `f(a, maximum=X, b)` → `f(a, b)`、`f(a, maximum=X)` → `f(a)`，
                #: 两种情况都合法，也不会留下 `, )` 这种难看的尾巴。
                k = hit.start() - 1
                while k >= 0 and new[k] in " \t":
                    k -= 1
                start = k if (k >= 0 and new[k] == ",") else hit.start()
                end = j
                #: `maximum=` 独占一行（前后只剩缩进/逗号/换行）⇒ 整行删掉，别留空行。
                line_start = new.rfind(eol, 0, start) + len(eol)
                line_end = new.find(eol, end)
                if (new[line_start:start].strip() == ""
                        and line_end >= 0
                        and new[end:line_end].strip() in ("", ",")):
                    new = new[:line_start] + new[line_end + len(eol):]
                    removed += 1
                    pos = line_start
                    continue
                new = new[:start] + new[end:]
                removed += 1
                pos = start
        if new != text:
            compile(new, str(py), "exec")  # 语法必须完好
            #: 反向自证：改完再扫一遍，保姆项的 maximum 必须一个都不剩。
            #: （"删了 28 处"不等于"该删的都删了"，也不等于"没删错别人的"。）
            left = [
                name for name in advice_consts
                if _still_capped(new, name)
            ]
            if left:
                print(f"× {rel} 仍有保姆项被钳制：{sorted(left)}")
                return 2
            if not check_only:
                py.write_bytes(new.encode("utf-8"))
            changed_files += 1
            print(f"  · {rel}: 已清掉本文件里的运行期钳制")
    print(f"  共删除 {removed} 处 maximum=，涉及 {changed_files} 个文件"
          f"{'（--check：未写盘）' if check_only else ''}")
    return 0


def _still_capped(text: str, name: str) -> bool:
    """该文件里 ``keys.<name>`` 所在的调用是否还带着 ``maximum=``。"""
    pos = 0
    while True:
        pos = text.find(f"keys.{name}", pos)
        if pos < 0:
            return False
        open_at = text.rfind("(", 0, pos)
        close_at = _match_paren(text, open_at) if open_at >= 0 else -1
        if close_at > pos and CALL_TAIL.search(text, pos, close_at):
            return True
        pos = max(close_at, pos + 1)


def main() -> int:
    check_only = "--check" in sys.argv
    data = json.loads(SCHEMA.read_bytes().decode("utf-8"))
    #: 保姆项 = 所有数值项里**没有**语义理由的那些。判定不依赖"是否已经改过 schema"，
    #: 所以 --check 与真跑得到的是同一份名单。
    advice = {k for k in _numeric_fields(data) if k not in SEMANTIC}
    print(f"  保姆项 {len(advice)} 个（要清掉运行期 maximum）")
    done = all(
        (spec.get("recommend_max") is not None and spec.get("max") is None)
        for k, spec in _numeric_fields(data).items() if k in advice
    )
    if done:
        #: 幂等：这个脚本只该跑一次。再跑一遍会把语义字段的 `bound_kind` 插两次
        #: （第一版没这道闸，重跑就会把 schema 写坏）。
        #: 已经是新形态 ⇒ **直接退出**，连运行期都不去扫（万一将来有人又手动加回一个
        #: `maximum=`，那是他自己要的行为，不该被一支一次性迁移脚本悄悄删掉）。
        print("  schema 已是 v0.67.3 形态（保姆项都有 recommend_max、无 max），无事可做")
        return 0
    else:
        rc = transform_schema(check_only)
        if rc:
            return rc
    return strip_runtime_caps(advice, check_only)


if __name__ == "__main__":
    raise SystemExit(main())
