# 总价旁边还有另一语境的单价时，收窄到仍在页面上、且只含适用价格的连续片段。
# 不取消 ambiguous_unit_price_context：收窄后仍含糊则继续拒绝。
from __future__ import annotations

import re
from typing import Any

from utils.offer_price_normalize import parse_price as _number
from utils.offer_quote_support import raw_text_supported
from utils.service_price_guard import infer_explicit_per_unit_price, listed_sale_unit_rates

_SPLIT = re.compile(r"(?<=[.!;])\s+|\n+|(\s+or\s+)|(\s*[•|;]\s*)", re.I)
_CURRENCY = re.compile(r"\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)")


def unit_price_context_is_ambiguous(text: str) -> bool:
    return (infer_explicit_per_unit_price(text) is None
            and infer_explicit_per_unit_price(text, prefer_first=True) is not None)


def _mentions_amount(text: str, amount: float) -> bool:
    return any(abs(float(match.group(1).replace(",", "")) - amount) <= 0.011
               for match in _CURRENCY.finditer(text))


def _discount_is_unit_rate(text: str, amount: float) -> bool:
    return any(abs(rate - amount) <= 0.011 for rate in listed_sale_unit_rates(text))


def _windows(raw_text: str) -> list[str]:
    """原文里的句子、子句，以及从开头切到各分隔符之前的前缀。"""
    text = str(raw_text or "").strip()
    if not text:
        return []
    parts = [part.strip() for part in _SPLIT.split(text) if part and part.strip() and not _SPLIT.fullmatch(part)]
    windows = []
    for part in parts:
        if part not in windows:
            windows.append(part)
        prefix = part
        # 从原文开头到该子句结束
        index = text.find(part)
        if index > 0:
            lead = text[:index + len(part)].strip()
            if lead not in windows:
                windows.append(lead)
    if text not in windows:
        windows.append(text)
    return windows


def narrow_offer_price_passage(raw_text: str, evidence: str, discount_price: Any) -> str | None:
    """当折扣价是套餐总价、原文里另有单价时，返回只含该总价的连续原文；否则返回 None。"""
    amount = _number(discount_price)
    text = str(raw_text or "").strip()
    if amount is None or not text or not unit_price_context_is_ambiguous(text):
        return None
    if _discount_is_unit_rate(text, float(amount)):
        # 折扣价本身就是某一档单价：多档单价不能收窄成其中一档
        return None
    options = []
    for window in _windows(text):
        if (window != text and _mentions_amount(window, float(amount))
                and not unit_price_context_is_ambiguous(window)
                and not _discount_is_unit_rate(window, float(amount))
                and raw_text_supported(window, evidence)):
            options.append(window)
    if not options:
        return None
    return max(options, key=len)
