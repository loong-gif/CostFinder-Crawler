# 写入前的证据校验：无依据的可选值清除；原文或促销事实得不到页面支持时整条隔离。
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Any, Mapping

from utils.clinic_service_extraction import is_promo_offer
from utils.decision_questions import (
    holds, requires_membership, requires_new_customer, sale_amount_question, section_requires_new_customer,
    states_promo_price)
from utils.offer_conditions import OfferEvidenceIssue, _normalize_text, sanitize_conditions
from utils.offer_price_context import narrow_offer_price_passage, unit_price_context_is_ambiguous
from utils.offer_quote_support import raw_text_supported, recover_contiguous_quote
from utils.offer_price_evidence import extract_price_evidence
from utils.offer_price_normalize import parse_price as _number
from utils.service_price_guard import quantity_has_bound
from utils.offer_purchase_semantics import service_supported_by_source


_CURRENCY = re.compile(r"\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)")
# GFM 删除线可以是单个或两个波浪号（~$150~ 与 ~~$150~~）
_UNIT_WORDS = {
    "unit": r"u(?:nit)?s?",
    "syringe": r"syringes?",
    "half_syringe": r"half[-\s]?syringes?",
    "vial": r"vials?",
    "treatment": r"treatments?",
    "session": r"sessions?",
    "package": r"packages?",
    "area": r"areas?",
    "ml": r"m[lL]",
    "mg": r"m[gG]",
}
# 删除线内的价格可以带单位（~$12/unit~）
_STRUCK_PRICE = re.compile(
    r"(?<!~)~{1,2}\s*\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    rf"(?:\s*/\s*(?:{'|'.join(_UNIT_WORDS.values())}))?\s*~{{1,2}}(?!~)"
)
# 「$N Value」里的 Value 跟在金额之后，说明该金额是原价；其后的金额不是原价
_REGULAR_PREFIX = re.compile(
    r"\b(?:was|reg(?:ular(?:ly)?)?\.?(?:\s+retail)?|retail|original(?:ly)?|normally|usually|list\s+price|compare\s+at"
    r"|(?<!\d\s)(?<!\d)value|valued\s+at)(?:\s+price)?(?:\s+of)?\s*[:=]?\s*$",
    re.I,
)
_REGULAR_WORD_SUFFIX = re.compile(r"^\s*[,;:()\-]*\s*(?:reg(?:ular(?:ly)?)?\.?|original|list\s+price)\b", re.I)
_VALUE_WORD_SUFFIX = re.compile(r"^\s*[,;:()\-]*\s*(?:total\s+)?value\b", re.I)
# 紧挨 save、savings of 的金额是优惠额，不是候选现价
_SAVE_PREFIX = re.compile(r"\b(?:(?:you\s+)?save|savings?(?:\s+of)?)\s*[:=]?\s*$", re.I)
# 页面写明的节省金额与节省百分比（"You save $150"、"$150 savings"、"Save 20%"、"-60%"、"20% off"）
_SAVING_AMOUNT = re.compile(
    r"\b(?:(?:you\s+)?save|savings?(?:\s+of)?)\s*[:=]?\s*\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"|\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:savings?|off)\b", re.I)
# 金额前写明它是现价（"Only $100"、"Your Price: $700"）
_DEAL_PREFIX = re.compile(r"\b(?:now|sale(?:\s+price)?|special(?:\s+price)?|member(?:\s+price)?|"
                          r"your\s+price|only|just|introductory|for)\b\s*[:=]?\s*$", re.I)
_SAVING_PERCENT = re.compile(r"(?:\bsave\s+|-\s*)(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*%\s*(?:off|savings?)\b", re.I)


@dataclass(frozen=True)
class OfferEvidenceDecision:
    accepted: bool
    reason: str
    offer: dict[str, Any]
    issues: tuple[OfferEvidenceIssue, ...] = ()


def _same_number(left: Any, right: Any, *, tolerance: float = 0.011) -> bool:
    left_number = _number(left)
    right_number = _number(right)
    return (
        left_number is not None
        and right_number is not None
        and abs(left_number - right_number) <= tolerance
    )


def _currency_mentions(text: str) -> list[tuple[float, int, int]]:
    mentions: list[tuple[float, int, int]] = []
    for match in _CURRENCY.finditer(str(text or "")):
        value = _number(match.group(1))
        if value is not None:
            mentions.append((value, match.start(), match.end()))
    return mentions


def _currency_windows(text: str, value: Any, *, radius: int = 55) -> list[str]:
    target = _number(value)
    if target is None:
        return []
    source = str(text or "")
    return [
        source[max(0, start - radius) : min(len(source), end + radius)]
        for amount, start, end in _currency_mentions(source)
        if abs(amount - target) <= 0.011
    ]


def _stated_saving_pairs(raw_text: str) -> set[tuple[float, float]]:
    """按明示节省额或百分比配对原价与现价，允许百分比取整。"""
    spans = [match.span() for match in _SAVING_AMOUNT.finditer(raw_text)]
    mentions = [(value, start) for value, start, _ in _currency_mentions(raw_text)
                if not any(left <= start < right for left, right in spans)]
    amounts = {value for value, _ in mentions}
    deal = {value for value, start in mentions if _DEAL_PREFIX.search(raw_text[max(0, start - 45):start])}
    savings = {_number(first or second) for first, second in _SAVING_AMOUNT.findall(raw_text)}
    percents = {float(first or second) for first, second in _SAVING_PERCENT.findall(raw_text)}
    return {(high, low) for high in amounts - deal for low in amounts if high > low > 0
            and (any(saving is not None and abs(high - low - saving) <= 0.011 for saving in savings)
                 or any(abs((high - low) * 100 / high - percent) < 1 for percent in percents))}


def _regular_price_supported(value: Any, raw_text: str) -> bool:
    badge = _badge_price_pair(raw_text)
    if badge and _same_number(badge[0], value):
        return True
    if any(_same_number(high, value) for high, _ in _stated_saving_pairs(raw_text)):
        return True
    # markdown 删除线标出的价格是原价
    if any(_same_number(_number(amount), value) for amount in _STRUCK_PRICE.findall(str(raw_text or ""))):
        return True
    parsed = extract_price_evidence(raw_text).get("regular_price")
    if _same_number(parsed, value):
        return True
    for amount, start, end in _currency_mentions(raw_text):
        if not _same_number(amount, value):
            continue
        prefix, suffix = raw_text[max(0, start - 45):start], raw_text[end:end + 45]
        if (_REGULAR_PREFIX.search(prefix) or _VALUE_WORD_SUFFIX.match(suffix)
                or (not _CURRENCY.search(suffix) and _REGULAR_WORD_SUFFIX.match(suffix))):
            return True
    return False


def _discount_price_supported(value: Any, raw_text: str, member_context: bool = False,
                              promo_context: str | None = None) -> bool:
    """金额必须出现在 offer 原文中；单个价格是否为促销价的措辞可以来自整张卡片（promo_context）。"""
    badge = _badge_price_pair(raw_text)
    if badge and _same_number(badge[1], value):
        return True
    if any(_same_number(low, value) for _, low in _stated_saving_pairs(raw_text)):
        return True
    parsed = extract_price_evidence(raw_text)
    if _same_number(parsed.get("discount_price"), value):
        return True
    mentions = _currency_mentions(raw_text)
    target = _number(value)
    if target is None:
        return False
    # $349 Savings of $50 中标签只修饰后一个金额。
    if len(mentions) == 2:
        (price, first, end), (saving, start, _) = mentions
        if (price == target and saving == parsed.get("discount_amount")
                and not _SAVE_PREFIX.search(raw_text[:first])
                and _SAVE_PREFIX.fullmatch(raw_text[end:start].strip())
                and not _regular_price_supported(price, raw_text)):
            return holds([sale_amount_question(raw_text)])[0]
    valid_amounts = set()
    for amount, start, end in mentions:
        prefix = raw_text[max(0, start - 45):start]
        if _SAVE_PREFIX.search(prefix) or re.match(r"^\s*(?:off|discount|savings?)\b", raw_text[end:], re.I):
            continue
        if amount == target and _DEAL_PREFIX.search(prefix):
            return True
        valid_amounts.add(amount)
    if target not in valid_amounts:
        return False
    if len(valid_amounts) >= 2:
        # 同一金额多次出现按一个计数
        regulars = {amount for amount in valid_amounts if _regular_price_supported(amount, raw_text)}
        return len(regulars) == 1 and target not in regulars and len(valid_amounts - regulars) == 1
    return bool(member_context or states_promo_price(promo_context or raw_text))


def _badge_price_pair(raw_text: str) -> tuple[float, float] | None:
    """An ordered price pair with a corroborating discount badge is explicit."""
    match = re.search(r"\$\s*(\d+(?:\.\d+)?)\s+\$\s*(\d+(?:\.\d+)?)\s+-\s*(\d+(?:\.\d+)?)\s*%", raw_text)
    if match:
        regular, discount, percent = map(float, match.groups())
        if regular > discount > 0 and abs((regular-discount)*100/regular-percent) < 1:
            return regular, discount
    return None


def stated_paid_and_delivered(raw_text: str) -> tuple[Decimal, Decimal] | None:
    """Recognize explicitly paid and free quantities of the same stated unit."""
    text = str(raw_text or "")
    for word,value in (("one",1),("two",2),("three",3),("four",4),("five",5),("six",6)):
        text = re.sub(r"\b"+word+r"\b",str(value),text,flags=re.I)
    units = "|".join(_UNIT_WORDS.values())
    forward = re.search(rf"\bbuy\s+(\d+)\s+({units})\b.{{0,60}}?\bget\s+(?:in\s+)?(?:(?:the|your)\s+)?(\d+)(st|nd|rd|th)?\s*(?:({units})\s*)?(?:for\s+)?free\b",text,re.I|re.S)
    if forward:
        paid,free = Decimal(forward[1]),Decimal(forward[3])
        if forward[5] and forward[2].lower().rstrip("s") != forward[5].lower().rstrip("s"):
            return None
        delivered = free if forward[4] else paid+free
        if paid>0 and delivered>paid and (not forward[4] or delivered==paid+1):return paid,delivered
    reverse = re.search(rf"\b(\d+)\s+free\s+({units})\b.{{0,35}}?purchase\s+of\s+(\d+)\s+({units})\b",text,re.I|re.S)
    if reverse and reverse[2].lower().rstrip("s")==reverse[4].lower().rstrip("s"):
        paid,free=Decimal(reverse[3]),Decimal(reverse[1])
        if paid>0 and free>0:return paid,paid+free
    return None


def _quantity_supported(value: Any, raw_text: str, *, minimum: bool = False) -> bool:
    number = _number(value)
    if number is None:
        return False
    shown = re.escape(f"{number:g}")
    units = "|".join(_UNIT_WORDS.values())
    if minimum:
        # 「20 to 300 units」这类区间的下限也是最低购买量
        return bool(re.search(rf"\b(?:minimum|min\.?|at\s+least)\s+{shown}\s*(?:{units})\b|"
            rf"\b{shown}\s*(?:\+|or\s+more)\s*(?:{units})\b|"
            rf"\b{shown}\s*(?:-|–|to)\s*\d+\s*(?:{units})\b|"
            rf"\b{shown}[ -]*(?:{units})\b.{{0,24}}?(?:minimum|at\s+least|or\s+more|\+)",raw_text,re.I))
    counts=stated_paid_and_delivered(raw_text)
    if counts is not None:
        # The paid count is not the delivered count when units are included free.
        if number in (counts[0],counts[1]-counts[0]):return False
        if number == counts[1]:return True
    return any(not quantity_has_bound(raw_text[max(0,match.start()-35):match.start()],raw_text[match.end():])
               for match in re.finditer(rf"\b{shown}\s*(?:{units})\b",raw_text,re.I))


def _unit_type_supported(value: Any, raw_text: str) -> bool:
    unit_type = str(value or "").strip().lower()
    if not unit_type or unit_type == "others":
        return True
    pattern = _UNIT_WORDS.get(unit_type)
    return bool(pattern and re.search(rf"\b(?:{pattern})\b", raw_text, re.I))


def _unit_price_supported(
    value: Any,
    raw_text: str,
    *,
    quantity: Any,
    discount_price: Any,
    single_item: bool,
) -> bool:
    target = _number(value)
    if target is None:
        return False
    for window in _currency_windows(raw_text, target):
        if re.search(
            r"(?:/|per)\s*(?:u(?:nit)?s?|syringes?|vials?|sessions?|treatments?|m[lL]|m[gG])\b",
            window,
            re.I,
        ):
            return True
    qty = _number(quantity)
    total = _number(discount_price)
    return bool(
        single_item
        and qty is not None
        and qty > 0
        and total is not None
        and abs(target * qty - total) <= 0.011
        and _quantity_supported(qty, raw_text)
        and _discount_price_supported(total, raw_text)
    )


def _discount_amount_supported(value: Any, raw_text: str) -> bool:
    amount = extract_price_evidence(raw_text).get("discount_amount")
    if amount is None and len(_currency_mentions(raw_text)) == 1:
        for line in raw_text.splitlines():
            if match := _SAVING_AMOUNT.fullmatch(line.strip()):
                amount = match[2]
                break
    return _same_number(amount, value)


def _discount_percent_supported(value: Any, raw_text: str) -> bool:
    if _same_number(extract_price_evidence(raw_text).get("discount_percent"), value):
        return True
    return any(_same_number(match[1] or match[2], value) for match in re.finditer(
        r"(?:-\s*|\bsave\s+)(\d+(?:\.\d+)?)\s*%|"
        r"(\d+(?:\.\d+)?)\s*(?:%|percent)\s+(?:off\b|(?:[\w-]+\s+){0,3}(?:savings?|discount)\b)", raw_text, re.I))


def _clear_unsupported(
    candidate: dict[str, Any],
    issues: list[OfferEvidenceIssue],
    *,
    field: str,
    supported: bool,
    replacement: Any = None,
) -> None:
    value = candidate.get(field)
    if value is None or supported:
        return
    issues.append(OfferEvidenceIssue(field, "not_supported_by_offer_raw_text", value))
    candidate[field] = replacement


def validate_offer_evidence(
    offer: Mapping[str, Any],
    evidence: str,
    *,
    member_context: bool = False,
    scope_text: str | None = None,
    section_text: str | None = None,
) -> OfferEvidenceDecision:
    """保留有页面依据的价格与条件；新客限制可继承 section 标题。"""
    candidate = dict(offer)
    source = str(evidence or "")
    raw_text = str(candidate.get("offer_raw_text") or "").strip()
    if not source.strip():
        return OfferEvidenceDecision(False, "missing_source_evidence", candidate)
    if raw_text and not raw_text_supported(raw_text, source):
        recovered = recover_contiguous_quote(raw_text, source)
        if recovered:
            raw_text = recovered
            candidate["offer_raw_text"] = recovered
    if not raw_text or not raw_text_supported(raw_text, source):
        return OfferEvidenceDecision(False, "offer_raw_text_not_supported", candidate)
    source_quote = candidate.get("source_offer_raw_text")
    if source_quote and (not raw_text_supported(str(source_quote), source)
                         or not raw_text_supported(raw_text, str(source_quote))):
        return OfferEvidenceDecision(False, "purchase_branch_not_supported", candidate)
    if unit_price_context_is_ambiguous(raw_text) and candidate.get("discount_price") is not None:
        narrowed = narrow_offer_price_passage(raw_text, source, candidate.get("discount_price"))
        if narrowed:
            raw_text = narrowed
            candidate["offer_raw_text"] = narrowed
    scope = f"{raw_text}\n{scope_text}" if scope_text else raw_text
    if unit_price_context_is_ambiguous(raw_text) and candidate.get("discount_price") is not None:
        return OfferEvidenceDecision(False, "ambiguous_unit_price_context", candidate)
    if re.search(r"\b(?:from|starting\s+at|starts?\s+(?:at|from))\s+\$", raw_text, re.I):
        candidate["price_model"] = "from"

    issues: list[OfferEvidenceIssue] = []
    sanitized_conditions, condition_issues = sanitize_conditions(
        candidate.get("conditions"),
        source,
    )
    if condition_issues:
        return OfferEvidenceDecision(
            False,
            "invalid_conditions_evidence",
            candidate,
            condition_issues,
        )
    candidate["conditions"] = sanitized_conditions or []
    _clear_unsupported(
        candidate,
        issues,
        field="regular_price",
        supported=_regular_price_supported(candidate.get("regular_price"), raw_text),
    )
    _clear_unsupported(
        candidate,
        issues,
        field="discount_price",
        supported=_discount_price_supported(candidate.get("discount_price"), raw_text, member_context, scope),
    )
    _clear_unsupported(
        candidate,
        issues,
        field="discount_amount",
        supported=_discount_amount_supported(candidate.get("discount_amount"), raw_text),
    )
    _clear_unsupported(
        candidate,
        issues,
        field="discount_percent",
        supported=_discount_percent_supported(candidate.get("discount_percent"), raw_text),
    )
    _clear_unsupported(
        candidate,
        issues,
        field="min_quantity",
        supported=_quantity_supported(candidate.get("min_quantity"), scope, minimum=True),
    )
    _clear_unsupported(
        candidate,
        issues,
        field="is_membership_required",
        supported=(
            not bool(candidate.get("is_membership_required"))
            or requires_membership(scope)
        ),
        replacement=False,
    )
    _clear_unsupported(
        candidate,
        issues,
        field="is_new_customer_required",
        supported=(
            not bool(candidate.get("is_new_customer_required"))
            or requires_new_customer(scope)
            or bool(section_text) and section_requires_new_customer(scope, section_text)
        ),
        replacement=False,
    )

    raw_items = candidate.get("items") if isinstance(candidate.get("items"), list) else []
    sanitized_items: list[dict[str, Any]] = []
    for index, raw_item in enumerate(raw_items):
        item = dict(raw_item) if isinstance(raw_item, Mapping) else {}
        prefix = f"items[{index}]"
        service_name = item.get("service_name")
        if service_name and str(service_name).casefold() != "others" and not service_supported_by_source(service_name, raw_text):
            issues.append(OfferEvidenceIssue(f"{prefix}.service_name", "not_supported_by_offer_raw_text", service_name))
            item["service_name"] = None
            item.pop("service_id", None)
        quantity = item.get("quantity")
        if quantity is not None and not _quantity_supported(quantity, raw_text):
            issues.append(OfferEvidenceIssue(f"{prefix}.quantity", "not_supported_by_offer_raw_text", quantity))
            item["quantity"] = None
        unit_price = item.get("unit_price")
        if unit_price is not None and not _unit_price_supported(
            unit_price,
            raw_text,
            quantity=item.get("quantity"),
            discount_price=candidate.get("discount_price"),
            single_item=len(raw_items) == 1,
        ):
            issues.append(OfferEvidenceIssue(f"{prefix}.unit_price", "not_supported_by_offer_raw_text", unit_price))
            item["unit_price"] = None
        unit_type = item.get("unit_type")
        if unit_type is not None and not _unit_type_supported(unit_type, raw_text):
            issues.append(OfferEvidenceIssue(f"{prefix}.unit_type", "not_supported_by_offer_raw_text", unit_type))
            item["unit_type"] = None
        service_area = str(item.get("service_area") or "").strip()
        if service_area and _normalize_text(service_area) not in _normalize_text(scope):
            issues.append(OfferEvidenceIssue(f"{prefix}.service_area", "not_supported_by_offer_raw_text", service_area))
            item["service_area"] = None
        sanitized_items.append(item)
    candidate["items"] = sanitized_items

    if not is_promo_offer(candidate) and not stated_paid_and_delivered(raw_text):
        return OfferEvidenceDecision(
            False,
            "no_supported_promo_fact",
            candidate,
            tuple(issues),
        )
    reason = "validated_with_sanitization" if issues else "validated"
    return OfferEvidenceDecision(True, reason, candidate, tuple(issues))
