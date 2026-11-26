# 与数据库触发器同口径的写前检查（supabase/migrations/20261120090000_quality_write_guards.sql）：
# 写入器先在 Python 里拒绝单条 offer，数据库触发器对所有写入路径兜底。正则同时用于 Python 与 SQL `~*`（\b 在 SQL 中写作 \y）。
from __future__ import annotations

import re
from typing import Any, Mapping

from utils.promo_offer_items_db import is_blanket_offer_text

ITEM_NAME_MAX_LENGTH = 60
PRICE_WORD_PATTERN = r"[$%]|\b(?:off|free|save|discount|savings?|percent)\b"
ESTIMATE_PATTERN = r"\(est\.?\)"
FROM_PRICE_PATTERN = r"\bfrom\s+\$"
# 行首的 "1)" "2)" 是列表序号，不参与括号配对
LIST_MARKER_PATTERN = r"^\s*\d+\)"
FRAGMENT_START_PATTERN = r"^\s*(?:\d+\)|[)(;:|.,-])"
TRAILING_PUNCTUATION_PATTERN = r"[\s,;:|.-]$"
# 存储内容不得含链接、图片标记或 URL（20261112090000_hard_constraints.sql 的 fn_has_link_markup）
LINK_MARKUP_PATTERN = r"(<a\s|\]\([^)]*\)|!\[|<img|https?://|mailto:|www\.[a-z0-9-]+\.[a-z])"
_DISCOUNT_FIELDS = ("discount_price", "discount_percent", "discount_amount")

_LINK_MARKUP_RE = re.compile(LINK_MARKUP_PATTERN, re.IGNORECASE)
_PRICE_WORD_RE = re.compile(PRICE_WORD_PATTERN, re.IGNORECASE)
_ESTIMATE_RE = re.compile(ESTIMATE_PATTERN, re.IGNORECASE)
_FROM_PRICE_RE = re.compile(FROM_PRICE_PATTERN, re.IGNORECASE)
_LIST_MARKER_RE = re.compile(LIST_MARKER_PATTERN, re.MULTILINE)


def sql_pattern(pattern: str) -> str:
    """Python 正则在 PostgreSQL `~*` 中的写法。"""
    return pattern.replace(r"\b", r"\y")


def has_link_markup(text: Any) -> bool:
    return bool(_LINK_MARKUP_RE.search(str(text or "")))


def has_discount_value(master: Mapping[str, Any]) -> bool:
    """active offer 必须有大于 0 的折后价、百分比或金额（chk_promo_has_discount）。"""
    return any(master.get(field) is not None and float(master[field]) > 0 for field in _DISCOUNT_FIELDS)


def parentheses_balanced(text: str) -> bool:
    stripped = _LIST_MARKER_RE.sub("", text)
    return stripped.count("(") == stripped.count(")")


def offer_text_problem(text: Any, price_model: Any) -> str:
    """active offer 原文的结构问题：空、括号不成对、删除线标记不成对、估价标记、"from $X" 未存为 price_model=from。"""
    raw = str(text or "")
    if not raw.strip():
        return "blank_raw_text"
    if not parentheses_balanced(raw):
        return "unclosed_parenthesis"
    if raw.count("~~") % 2:
        return "unpaired_strikethrough"
    if _ESTIMATE_RE.search(raw):
        return "estimated_price"
    if (price_model or "total") != "from" and _FROM_PRICE_RE.search(raw):
        return "from_price_not_from_model"
    return ""


def stored_item_name_problem(name: Any, offer_raw_text: Any) -> str:
    """item_name 的结构问题。blanket offer 的名称是原文短标签，只检查非空、长度与单行。"""
    text = str(name or "")
    if not text.strip():
        return "empty"
    if len(text) > ITEM_NAME_MAX_LENGTH:
        return "too_long"
    if re.search(r"[\r\n]", text):
        return "multiline"
    if is_blanket_offer_text(str(offer_raw_text or "")):
        return ""
    if _PRICE_WORD_RE.search(text):
        return "price_or_discount_words"
    if text.count("(") != text.count(")"):
        return "unbalanced_parenthesis"
    if re.match(FRAGMENT_START_PATTERN, text):
        return "fragment_start"
    if re.search(TRAILING_PUNCTUATION_PATTERN, text):
        return "trailing_punctuation"
    return ""
