"""共享价格的购买选项列表解析：把 "A or B $99" 这类原文拆成各个选项。"""
from __future__ import annotations

import re

from utils.offer_bundle_semantics import _BUY_GET

_OR_SPLIT = re.compile(r"\s*,\s*|\s+or\s+|\s+and\s+|\s*/\s*|\s+或\s+", re.I)
_CHOICE_INVALID = re.compile(
    r"\bor\s+(?:more|less|fewer|equal|any)\b|\b(?:minimum|at least|not|exclude|sign|email|text)\b",
    re.I,
)
# 选项之间的连接词与逗号，用来把原文切成一个个选项片段
_CONNECTOR = re.compile(r"(\s*,\s*|\s+or\s+|\s+and\s+|\s+或\s+)", re.I)
# 数字 + 可选单位，紧接 "/" 且右侧以数字开头：分数（1/2）、规格（6cc / 6 Vials、20 units / 30 units）
_NUMERIC_SLASH = re.compile(r"\d+(?:\.\d+)?\s*[A-Za-z]*\s*/\s*(?=\d)")
# 无空格的单词链（Shoulder/Trap、Botox/Dysport/Xeomin）
_SLASH_MASK = "\x00"
# 美国州缩写（精确字典）：逗号后紧跟州缩写是地名（Vancouver, WA）
_US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
# 服务名列表里每一项都很短；超过这个词数的片段是整句话
_MAX_CHOICE_WORDS = 4


def _mask_non_separator_slashes(choices: str) -> str:
    """把数字之间的 "/" 换成占位符：分数（1/2 Syringe）与规格（6cc / 6 Vials）不是选项分隔符。
    词之间的 "/"（Jaw/Masseter、Botox/Dysport）仍按选项处理；变体规格（Shoulder/Trap TOX）在 normalize_purchase_offers
    里因带 purchase_variant 不进入拆分。"""
    pieces = _CONNECTOR.split(choices)
    for index in range(0, len(pieces), 2):
        pieces[index] = _NUMERIC_SLASH.sub(lambda m: m.group(0).replace("/", _SLASH_MASK), pieces[index])
    return "".join(pieces)


def _valid_choice_parts(parts: list[str]) -> bool:
    if len(parts) < 2:
        return False
    return all(part and not re.search(r"\$|%|\b(?:off|free|when|with)\b", part, re.I) for part in parts)


def _split_choice_list(choices: str) -> list[str]:
    if _CHOICE_INVALID.search(choices):
        return []
    masked = _mask_non_separator_slashes(choices)
    parts = [part.strip(" ,:").replace(_SLASH_MASK, "/") for part in _OR_SPLIT.split(masked) if part.strip(" ,:")]
    return parts if _valid_choice_parts(parts) else []


def _is_sentence_not_list(parts: list[str]) -> bool:
    """行首价格后面的文字被逗号切开时，任何一段超过 _MAX_CHOICE_WORDS 个词，或非首段以州缩写开头，
    说明这是一句话或地名（"$10 per unit Botox is available now at our Vancouver, WA location"），不是服务名列表。"""
    return any(len(part.split()) > _MAX_CHOICE_WORDS for part in parts) or any(
        part.split()[0] in _US_STATES for part in parts[1:])


def _choice_parts(raw: str) -> tuple[list[str], str, str] | None:
    """Parse independent shared-price lists, not conjunctions in restrictions."""
    if _BUY_GET.search(raw):
        return None
    prefix, suffix, choices = "", "", ""
    lead_list = False
    percent = re.search(r"\b\d+(?:\.\d+)?\s*%\s*off\s+", raw, re.I)
    dollar_off = re.search(r"^\$\s*[\d,]+(?:\.\d+)?\s+off\s+", raw.strip(), re.I)
    trail_pct = re.search(r":\s*\d+(?:\.\d+)?\s*%\s*off\s*$", raw.strip(), re.I)
    if percent:
        start = percent.end()
        tail = re.search(r"[.;\n]|\s+(?:when|with|valid|minimum|excluding|only|cannot)\b", raw[start:], re.I)
        end = start + tail.start() if tail else len(raw)
        choices, prefix, suffix = raw[start:end].strip(), raw[:start].strip(), raw[end:].strip()
    elif dollar_off:
        start = dollar_off.end()
        tail = re.search(r"[.;\n]|\s+(?:when|with|valid|minimum|excluding|only|cannot)\b", raw[start:], re.I)
        end = start + tail.start() if tail else len(raw)
        choices, prefix, suffix = raw[start:end].strip(), raw[:start].strip(), raw[end:].strip()
    elif trail_pct:
        choices = raw[:trail_pct.start()].strip(" :")
        prefix, suffix = "", raw[trail_pct.start() + 1 :].strip()
    else:
        lead_price = re.match(r"^\$\s*[\d,]+(?:\.\d+)?(?:\s*/\s*(?:unit|area|syringe|session))?\s+(.+)$", raw.strip(), re.I)
        if lead_price:
            lead_list = True
            choices = lead_price.group(1).strip()
            prefix = re.match(r"^\$\s*[\d,]+(?:\.\d+)?(?:\s*/\s*(?:unit|area|syringe|session))?\s*", raw.strip(), re.I)
            prefix = prefix.group(0).strip() if prefix else ""
            suffix = ""
            tail = re.search(r"\s*[\(（].*[\)）]\s*$", choices)
            if tail:
                suffix = choices[tail.start() :].strip()
                choices = choices[: tail.start()].strip()
        else:
            if not re.search(r"\bor\b|或|/", raw, re.I):
                return None
            money = re.search(r"(?:优惠价|特价)?\s*\$\s*\d|(?:regular|reg\.?|原价)\s*[\$\d]", raw, re.I)
            if money is None:
                money = re.search(r"\$\s*\d", raw)
            if money is None:
                return None
            choices, prefix, suffix = raw[: money.start()].strip(" :"), "", raw[money.start() :].strip()
            choices = re.sub(r"^choose\s+(?:one\s*:\s*)?", "", choices, flags=re.I)
            choices = re.sub(r"(?:优惠价|特价)\s*$", "", choices, flags=re.I).strip()
            connector = re.search(r"\s+(?:[–—-]\s+)?(?:for|at|only|just|now|as low as)\s*$", choices, re.I)
            if connector:
                suffix = f"{connector.group().strip()} {suffix}"
                choices = choices[: connector.start()].strip()
            # 选项前面还有 "名称 - " 引导头（Celluma Facial - choose Wrinkle or Acne $179 Value）：
            # 这是同一个商品的规格选择，一个价格对应选一个，不是并列的多个 offer
            if re.search(r"\s[–—-]\s", choices):
                return None
    if not re.search(r",|\bor\b|\band\b|或|/", choices, re.I):
        return None
    parts = _split_choice_list(choices)
    if not parts or (lead_list and _is_sentence_not_list(parts)):
        return None
    return parts, prefix, suffix
