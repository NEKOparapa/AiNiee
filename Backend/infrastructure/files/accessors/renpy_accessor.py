from dataclasses import dataclass
import re
from typing import Optional


_BRACKET_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CLOSING_BRACKETS = frozenset(_BRACKET_PAIRS.values())
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class RenpyDialogueSpan:
    """Ren'Py 单行对白解析结果，索引均基于传入的原始行字符串。"""
    tag: Optional[str]
    text: str
    quote_start: int
    quote_end: int


def is_escaped_quote(text: str, pos: int) -> bool:
    """检查指定位置的引号是否被反斜杠转义。"""
    if pos <= 0:
        return False
    backslash_count = 0
    check_pos = pos - 1
    while check_pos >= 0 and text[check_pos] == "\\":
        backslash_count += 1
        check_pos -= 1
    return backslash_count % 2 == 1


def find_first_unescaped_quote(text: str, start: int = 0) -> int:
    """从前往后查找第一个未转义的双引号。"""
    pos = start
    while pos < len(text):
        if text[pos] == '"' and not is_escaped_quote(text, pos):
            return pos
        pos += 1
    return -1


def find_last_unescaped_quote(text: str, end: int = -1) -> int:
    """从后往前查找最后一个未转义的双引号。"""
    if end == -1:
        end = len(text)
    pos = end - 1
    while pos >= 0:
        if text[pos] == '"' and not is_escaped_quote(text, pos):
            return pos
        pos -= 1
    return -1


def _scan_string_literal(text: str, start: int) -> int:
    """扫描单引号或双引号字符串字面量，返回闭合引号后的索引；未闭合时返回 -1。"""
    quote_char = text[start]
    delimiter = quote_char * 3 if text.startswith(quote_char * 3, start) else quote_char
    pos = start + len(delimiter)
    while pos < len(text):
        if text[pos] == "\\":
            pos += 2
            continue
        if text.startswith(delimiter, pos):
            return pos + len(delimiter)
        pos += 1
    return -1


def _scan_balanced_group(text: str, start: int) -> int:
    """扫描平衡的括号组 () / [] / {}，跳过内部字符串字面量；未闭合时返回 -1。"""
    opener = text[start]
    expected_closer = _BRACKET_PAIRS.get(opener)
    if expected_closer is None:
        return -1
    stack = [expected_closer]
    pos = start + 1
    while pos < len(text) and stack:
        ch = text[pos]
        if ch in ('"', "'"):
            next_pos = _scan_string_literal(text, pos)
            if next_pos == -1:
                return -1
            pos = next_pos
            continue
        if ch in _BRACKET_PAIRS:
            stack.append(_BRACKET_PAIRS[ch])
            pos += 1
        elif ch in _CLOSING_BRACKETS:
            if ch != stack[-1]:
                return -1
            stack.pop()
            pos += 1
        elif ch == "#":
            return -1
        else:
            pos += 1
    return pos if not stack else -1


def _scan_simple_expression(text: str, start: int) -> int:
    """扫描 Ren'Py simple_expression（顶层遇到空白或注释即结束）；无效时返回 -1。"""
    if start >= len(text):
        return -1
    first = text[start]
    if not (first.isalnum() or first == "_" or first in _BRACKET_PAIRS):
        return -1

    pos = start
    while pos < len(text):
        ch = text[pos]
        if ch.isspace() or ch == "#":
            break
        if ch in _BRACKET_PAIRS:
            next_pos = _scan_balanced_group(text, pos)
            if next_pos == -1:
                return -1
            pos = next_pos
            continue
        if ch in _CLOSING_BRACKETS or ch in ('"', "'"):
            return -1
        pos += 1
    return pos if pos > start else -1


def is_valid_say_suffix(suffix: str) -> bool:
    """
    判断对白闭合引号后的剩余内容是否为合法的 Ren'Py say 语句尾部子句。
    支持：空白、行尾注释 `# ...`、参数元组 `(800, 350, "bottomLeft")`、
    `with <expr>`、`nointeract`、`id <id_or_str>`、`interact <expr>` 及其组合。
    """
    suffix = suffix.rstrip("\r\n")
    pos = 0
    n = len(suffix)
    while pos < n:
        has_leading_space = suffix[pos].isspace()
        while pos < n and suffix[pos].isspace():
            pos += 1
        if pos >= n:
            return True

        ch = suffix[pos]
        if ch == "#":
            return True

        if ch == "(":
            next_pos = _scan_balanced_group(suffix, pos)
            if next_pos == -1:
                return False
            pos = next_pos
            continue

        if not has_leading_space:
            return False

        match = _IDENTIFIER_RE.match(suffix, pos)
        if not match:
            return False
        keyword = match.group(0)
        kw_end = match.end()

        if keyword == "nointeract":
            pos = kw_end
            continue

        if keyword == "id":
            if kw_end >= n or not suffix[kw_end].isspace():
                return False
            arg_pos = kw_end
            while arg_pos < n and suffix[arg_pos].isspace():
                arg_pos += 1
            if arg_pos >= n:
                return False
            if suffix[arg_pos] in ('"', "'"):
                next_pos = _scan_string_literal(suffix, arg_pos)
                if next_pos == -1:
                    return False
                pos = next_pos
            else:
                id_match = _IDENTIFIER_RE.match(suffix, arg_pos)
                if not id_match:
                    return False
                pos = id_match.end()
            continue

        if keyword in ("with", "interact"):
            if kw_end >= n or not suffix[kw_end].isspace():
                return False
            expr_pos = kw_end
            while expr_pos < n and suffix[expr_pos].isspace():
                expr_pos += 1
            if expr_pos >= n:
                return False
            next_pos = _scan_simple_expression(suffix, expr_pos)
            if next_pos == -1:
                return False
            pos = next_pos
            continue

        return False

    return True


def _find_dialogue_end(content: str, quote_start: int) -> int:
    """从对白左引号出发，寻找使尾部成为合法 say 后缀的右引号（兼容内部未转义引号）。"""
    pos = quote_start + 1
    while True:
        close_quote = find_first_unescaped_quote(content, pos)
        if close_quote == -1:
            return -1
        if is_valid_say_suffix(content[close_quote + 1:]):
            return close_quote
        pos = close_quote + 1


def parse_renpy_dialogue_line(line: str) -> Optional[RenpyDialogueSpan]:
    """
    解析单行 Ren'Py 对白（或 old/new 条目），返回 (tag, text, quote_start, quote_end)。
    """
    content = line.rstrip("\r\n")
    n = len(content)
    pos = 0
    while pos < n and (content[pos].isspace() or content[pos] == "\ufeff"):
        pos += 1
    if pos >= n:
        return None

    # 1. 行首直接为双引号：旁白、"角色名" "对白"、或带未转义内部引号的旁白
    if content[pos] == '"':
        q1_start = pos
        q1_end = find_first_unescaped_quote(content, q1_start + 1)
        if q1_end == -1:
            return None

        after_q1 = content[q1_end + 1:]
        if is_valid_say_suffix(after_q1):
            return RenpyDialogueSpan(
                tag=None,
                text=content[q1_start + 1:q1_end],
                quote_start=q1_start,
                quote_end=q1_end,
            )

        if after_q1 and after_q1[0].isspace():
            q2_pos = q1_end + 1
            while q2_pos < n and content[q2_pos].isspace():
                q2_pos += 1
            if q2_pos < n and content[q2_pos] == '"':
                q2_end = _find_dialogue_end(content, q2_pos)
                if q2_end != -1:
                    return RenpyDialogueSpan(
                        tag=content[q1_start:q1_end + 1],
                        text=content[q2_pos + 1:q2_end],
                        quote_start=q2_pos,
                        quote_end=q2_end,
                    )

        narration_end = _find_dialogue_end(content, q1_start)
        if narration_end != -1:
            return RenpyDialogueSpan(
                tag=None,
                text=content[q1_start + 1:narration_end],
                quote_start=q1_start,
                quote_end=narration_end,
            )
        return None

    # 2. 行首为 Tag / Character(...) / old / new：在顶层（括号深度 0）定位对白左引号
    scan_pos = pos
    while scan_pos < n:
        ch = content[scan_pos]
        if ch == '"':
            prev_ch = content[scan_pos - 1]
            if not (prev_ch.isspace() or prev_ch in (")", "]")):
                return None
            tag = content[pos:scan_pos].strip()
            if not tag:
                return None
            quote_end = _find_dialogue_end(content, scan_pos)
            if quote_end == -1:
                return None
            return RenpyDialogueSpan(
                tag=tag,
                text=content[scan_pos + 1:quote_end],
                quote_start=scan_pos,
                quote_end=quote_end,
            )
        if ch == "'":
            next_pos = _scan_string_literal(content, scan_pos)
            if next_pos == -1:
                return None
            scan_pos = next_pos
            continue
        if ch in _BRACKET_PAIRS:
            next_pos = _scan_balanced_group(content, scan_pos)
            if next_pos == -1:
                return None
            scan_pos = next_pos
            continue
        if ch == "#":
            return None
        scan_pos += 1

    return None
