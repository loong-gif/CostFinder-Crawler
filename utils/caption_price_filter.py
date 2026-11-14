"""
Utilities for detecting price-related signals in social captions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List

from utils.price_decisions import states_bare_price


@dataclass(frozen=True)
class PriceSignal:
    label: str
    match_text: str


PRICE_SIGNAL_PATTERNS = [
    (
        "currency_amount",
        re.compile(
            r"(?<!\w)(?:[$€£]\s?\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?(?:\s*[-/]\s*[$€£]?\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)?)",
            re.IGNORECASE,
        ),
    ),
    (
        "currency_word_amount",
        re.compile(
            r"(?<!\w)\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?\s*(?:usd|dollars?|bucks)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "discount_percent",
        re.compile(
            r"\b(?:save|get|take|enjoy|extra)?\s*\d{1,3}%\s*(?:off|discount|savings?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "save_amount",
        re.compile(
            r"\b(?:save|saving|savings of|get)\s+(?:up to\s+)?[$€£]?\s?\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "per_unit_price",
        re.compile(
            r"(?:(?:[$€£]\s?\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)|(?:\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?\s*(?:usd|dollars?)))\s*(?:/|per)\s*(?:unit|u|syringe|half syringe|session|treatment|area|ml|month|weekly|week|year|package|laser session|vial)\b",
            re.IGNORECASE,
        ),
    ),
]


def normalize_caption_text(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def extract_price_signals(text: str) -> List[PriceSignal]:
    normalized = normalize_caption_text(text)
    if not normalized:
        return []

    signals: List[PriceSignal] = []
    seen = set()

    for label, pattern in PRICE_SIGNAL_PATTERNS:
        for match in pattern.finditer(normalized):
            snippet = match.group(0).strip(" ,.;:()[]{}")
            if not snippet:
                continue
            dedupe_key = (label, snippet.lower())
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            signals.append(PriceSignal(label=label, match_text=snippet))

    return signals


def caption_contains_price_info(text: str) -> bool:
    """写明货币、百分比折扣或按单位计价的价格；只有不带货币符号的数字时，由决策模型判断其中是否有价格。"""
    if extract_price_signals(text):
        return True
    return bool(re.search(r"\d", text or "")) and states_bare_price(text)
