# 写入前按 utils/db_write_rules 的结构规则清洗 offer 原文与 item_name：格式问题（换行、首尾标点、括号或删除线不成对、
# 名称带价格措辞、名称过长）不是事实错误，清洗后照常写入；清洗后仍不合格的才拒绝。价格与事实不在这里修改。
from __future__ import annotations

import re
from typing import Any, Sequence

from utils.db_write_rules import (
    FRAGMENT_START_PATTERN, ITEM_NAME_MAX_LENGTH, LIST_MARKER_PATTERN, PRICE_WORD_PATTERN, TRAILING_PUNCTUATION_PATTERN,
    has_link_markup,
)
from utils.promo_extraction import merge_content_blocks

_PRICE_WORD_RE = re.compile(PRICE_WORD_PATTERN, re.IGNORECASE)
_LIST_MARKER_RE = re.compile(LIST_MARKER_PATTERN, re.MULTILINE)
# 名称里的价格短语：可带 "up to" 前缀与 "/unit"、"per treatment"、"off" 后缀
_PRICE_PHRASE_RE = re.compile(
    r"(?:\bup\s+to\s+)?(?:\$\s*\d[\d,]*(?:\.\d+)?|\b\d+(?:\.\d+)?\s*(?:%|percent\b))"
    r"(?:\s*(?:/|\bper\b)\s*[a-z]+)?(?:\s+off\b)?", re.IGNORECASE)
# 删掉价格措辞后留在两端的连接词与分隔符
_DANGLING_RE = re.compile(r"^(?:(?:and|or|for|of|with|to|at|on|&|\+|\||/|-|–|—)\s+)+|(?:\s+(?:and|or|for|of|with|to|at|on|&|\+|\||/|-|–|—))+$",
                          re.IGNORECASE)
_STRUCK_OPEN_RE = re.compile(r"~~(\s*\$\s*\d[\d,]*(?:\.\d+)?(?:\s*/\s*[a-z]+)?)(?!\s*~~)", re.IGNORECASE)
# 渲染成纯文本后仍留下的邮件地址与网址词，连同只包着它的括号一起去掉
_LINK_WORD = r"(?:mailto:|www\.[a-z0-9-]+\.[a-z])[^\s()]*"
_LINK_RESIDUE_RE = re.compile(rf"\(\s*{_LINK_WORD}\s*\)|{_LINK_WORD}", re.IGNORECASE)


def _paren_groups(text: str) -> list[tuple[int, int]]:
    """成对括号 (起点, 终点含右括号) 与不成对括号的位置（终点为 -1 表示没有配对）。"""
    stack: list[int] = []
    groups: list[tuple[int, int]] = []
    for index, char in enumerate(text):
        if char == "(":
            stack.append(index)
        elif char == ")":
            groups.append((stack.pop(), index) if stack else (index, -1))
    return groups + [(index, -1) for index in stack]


def _tidy_name(text: str) -> str:
    text = " ".join(text.split())
    text = re.sub(r"\s+(?=[:,;!?)])", "", text)
    text = re.sub(r"\(\s+", "(", text)
    # 删掉词后连续出现的分隔符只留一个
    text = re.sub(r"(?:\s*[&+|/]\s*){2,}", " | ", text)
    previous = None
    while previous != text:
        previous = text
        text = re.sub(FRAGMENT_START_PATTERN, "", text).strip()
        text = re.sub(TRAILING_PUNCTUATION_PATTERN.replace("$", "+$"), "", text).strip()
        text = _DANGLING_RE.sub("", text).strip()
    return text


def repaired_item_name(name: Any) -> str:
    """item_name 的结构清洗：换行并成空格；去掉含价格措辞的括号段、价格短语与折扣词；去掉不成对的括号；
    去掉首尾的标点与连接词；超过 ITEM_NAME_MAX_LENGTH 时在词边界截断。结果为空表示名称里只有价格措辞。"""
    text = _LIST_MARKER_RE.sub("", " ".join(str(name or "").split()))
    for start, end in sorted(_paren_groups(text), reverse=True):
        if end != -1 and _PRICE_WORD_RE.search(text[start:end + 1]):
            text = text[:start] + " " + text[end + 1:]
    text = _PRICE_PHRASE_RE.sub(" ", text)
    text = _PRICE_WORD_RE.sub(" ", text)
    for start, end in sorted(_paren_groups(text), reverse=True):
        if end == -1:
            text = text[:start] + " " + text[start + 1:]
    text = _tidy_name(text)
    if len(text) > ITEM_NAME_MAX_LENGTH:
        cut = text[:ITEM_NAME_MAX_LENGTH + 1]
        text = _tidy_name(cut[:cut.rfind(" ")] if " " in cut else cut[:ITEM_NAME_MAX_LENGTH])
        if text.count("(") != text.count(")"):
            text = _tidy_name(text[:text.rfind("(")])
    return text


def repaired_content(content: Sequence[Any]) -> list:
    """promotion_content 中带链接的条目取页面文字并去掉网址残留，仍带链接的条目单独去掉；其余条目原样保留。"""
    result: list = []
    for entry in content:
        if not has_link_markup(entry):
            result.append(entry)
            continue
        for merged in merge_content_blocks([str(entry).splitlines()]):
            lines = (" ".join(_LINK_RESIDUE_RE.sub(" ", line).split()) for line in merged.splitlines())
            cleaned = "\n".join(line for line in lines if line)
            if cleaned and not has_link_markup(cleaned):
                result.append(cleaned)
    return result


def repaired_offer_text(text: Any) -> str:
    """offer 原文的结构清洗（原文是页面引用，只补齐或去掉标记，不改文字）：
    删除线只有开头 "~~$135" 时在金额后补上 "~~"，其余不成对的 "~~" 去掉；
    不成对的 "(" 在它所在的一段（到换行或 " | " 为止）末尾补上 ")"，不成对的 ")" 去掉。行首的 "1)" 是列表序号，不参与配对。"""
    raw = str(text or "")
    if raw.count("~~") % 2:
        closed = _STRUCK_OPEN_RE.sub(lambda m: f"~~{m.group(1)}~~", raw, count=1)
        if closed.count("~~") % 2 == 0:
            raw = closed
        else:
            position = raw.rfind("~~")
            raw = raw[:position] + raw[position + 2:]
    markers = {match.end() - 1 for match in _LIST_MARKER_RE.finditer(raw)}
    masked = "".join("]" if index in markers else char for index, char in enumerate(raw))
    for start, end in sorted(_paren_groups(masked), reverse=True):
        if end != -1:
            continue
        if raw[start] == ")":
            raw = raw[:start] + raw[start + 1:]
            continue
        boundary = [position for position in (raw.find("\n", start), raw.find(" | ", start)) if position != -1]
        close = min(boundary) if boundary else len(raw)
        while close > start + 1 and raw[close - 1].isspace():
            close -= 1
        raw = raw[:close] + ")" + raw[close:]
    return raw
