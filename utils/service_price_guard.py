from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from utils.clinic_services_search import url_path_score, url_path_scores
from utils.price_decisions import MARKET_AVERAGE, PROMOTIONAL, answers, price_role_question, subtreatment_question

_CURRENCY_RE = re.compile(r"\$\s*(\d+(?:\.\d+)?)")
_UNIT_COUNT_RE = re.compile(
    r"(?:up\s+to\s+)?(\d+)\s*(?:u\b|units?\b)",
    re.IGNORECASE,
)
# 「20, 40 or 60 Units」：单位只写在最后一个数字后面，几个数字是可选的购买数量，最后一个不是交付数量
_COUNT_CHOICES_BEFORE = re.compile(r"\d+\s*(?:,|/|\bor\b|\band\b)\s*$", re.IGNORECASE)
_PER_UNIT_SIGNAL = re.compile(
    r"\$\s*\d+(?:\.\d+)?\s*(?:(?:/|per)\s*|a\s+)(?:u(?:nit)?s?)\b",
    re.IGNORECASE,
)
_PRICE_NUMBER = r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
_UNIT_WORDS = r"(?:u(?:nit)?s?|half[-\s]?syringes?|syringes?|vials?|sessions?|treatments?|areas?|shots?|ml|mg)"
_EXPLICIT_PER_UNIT_PRICE = re.compile(
    rf"\$\s*{_PRICE_NUMBER}\s*(?:(?:/|per)\s*|a\s+){_UNIT_WORDS}\b"
    rf"|\$\s*{_PRICE_NUMBER}\s+each\b"
    rf"|\beach\s+{_UNIT_WORDS}\s+is\s+(?:only\s+)?\$\s*{_PRICE_NUMBER}",
    re.IGNORECASE,
)
# 节省额：前缀 save/saving/savings (of)，或后缀 off
_SAVINGS_PREFIX = re.compile(r"\b(?:save|saving|savings)\s*(?:of\s*)?[:\-]?\s*$", re.IGNORECASE)
_SAVINGS_SUFFIX = re.compile(r"\s*(?:off|discount)\b", re.IGNORECASE)
_VALID_CLINIC_SERVICE_UNITS = frozenset(
    {"unit", "syringe", "vial", "session", "treatment", "area", "shot"}
)


@dataclass(frozen=True)
class ServiceCatalogDecision:
    accepted: bool
    reason: str
    normalized_item: dict[str, Any] | None = None


def normalize_source_url(url: str) -> str:
    return str(url or "").strip().rstrip("/")


def is_catalog_ineligible_url(source_url: str) -> bool:
    return url_path_score(normalize_source_url(source_url)) < 0


def should_replace_source_url(existing_url: str | None, new_url: str) -> bool:
    existing = normalize_source_url(existing_url or "")
    incoming = normalize_source_url(new_url)
    if not incoming:
        return False
    if not existing:
        return True
    incoming_score, existing_score = url_path_scores([incoming, existing])
    return incoming_score >= existing_score


def _positive(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _price_window(text: str, price: float, *, radius: int = 220) -> str:
    evidence = str(text or "")
    needle = f"{price:g}"
    for match in _CURRENCY_RE.finditer(evidence):
        amount = _positive(match.group(1))
        if amount is None:
            continue
        if abs(amount - price) > 0.01 and abs(amount - round(price)) > 0.01:
            continue
        start = max(0, match.start() - radius)
        end = min(len(evidence), match.end() + radius)
        return evidence[start:end]
    return evidence


def infer_unit_count(text: str, price: float | None = None) -> tuple[int | None, bool]:
    """Return explicit unit count near a price mention; bool = upper-bound wording."""
    blob = _price_window(str(text or ""), price) if price is not None else str(text or "")
    match = _UNIT_COUNT_RE.search(blob)
    if not match:
        return None, False
    try:
        count = int(match.group(1))
    except (TypeError, ValueError):
        return None, False
    if count <= 0:
        return None, False
    upper_bound = bool(re.search(r"up\s+to\s+" + re.escape(match.group(1)), blob, re.I))
    return count, upper_bound


def listed_sale_unit_rates(text: str) -> list[float]:
    """Sale per-unit rates written in the text, excluding regular/list and savings amounts."""
    candidates: list[float] = []
    source = str(text or "")
    for match in _EXPLICIT_PER_UNIT_PRICE.finditer(source):
        prefix = source[max(0, match.start() - 28) : match.start()]
        if re.search(
            r"\b(?:reg(?:ular(?:ly)?)?|original|list)\.?\s*(?:price)?[.:=\-]?\s*$",
            prefix,
            re.IGNORECASE,
        ):
            continue
        if _SAVINGS_PREFIX.search(prefix) or _SAVINGS_SUFFIX.match(source, match.end()):
            continue
        try:
            value = float(next(group for group in match.groups() if group is not None).replace(",", ""))
        except (TypeError, ValueError, StopIteration):
            continue
        if value > 0:
            candidates.append(value)
    return candidates


def infer_explicit_per_unit_price(text: str, *, prefer_first: bool = False) -> float | None:
    """Return a source-stated sale rate when it is unambiguous.

    Regular/list rates are excluded. When a membership-only offer states a
    member rate followed by a non-member rate, the first rate is the sale rate;
    callers opt into that interpretation with ``prefer_first``.
    """
    candidates = listed_sale_unit_rates(text)
    if not candidates:
        return None
    if all(abs(value - candidates[0]) <= 0.011 for value in candidates):
        return candidates[0]
    return candidates[0] if prefer_first else None


def quantity_has_bound(prefix: str, suffix: str) -> bool:
    """Distinguish a purchase condition or upper bound from delivered units."""
    return bool(
        re.search(r"\b(?:up\s+to|minimum|min\.?|at\s+least|more\s+than|first)\s*$", prefix, re.I)
        or re.match(r"\s*(?:minimum\b|min\b|or\s+(?:more|fewer|less)\b|\+)", suffix, re.I)
        or re.search(r"\d\s*[-–]\s*$", prefix)
        or re.match(r"\s*[-–]\s*\d", suffix)
    )


def derive_offer_item_pricing(
    offer: dict[str, Any],
    *,
    evidence: str = "",
) -> list[dict[str, Any]]:
    """Fill quantity and per-unit discount price on offer items when evidence is explicit."""
    items = [dict(item) for item in (offer.get("items") or [])]
    if not items:
        return items
    blob = "\n".join(
        part
        for part in (
            str(offer.get("offer_raw_text") or ""),
            str(evidence or ""),
            str(items[0].get("service_name") or ""),
        )
        if part
    )
    discount_total = _positive(offer.get("discount_price"))
    price_is_per_unit = bool(_PER_UNIT_SIGNAL.search(blob))
    explicit_unit_price = infer_explicit_per_unit_price(
        blob,
        prefer_first=bool(offer.get("is_membership_required")),
    )
    # The catalogue helper also understands upper bounds; an Offer quantity
    # must be an actual delivered count, not a minimum purchase condition.
    counts = {
        int(match.group(1))
        for match in _UNIT_COUNT_RE.finditer(blob)
        if int(match.group(1)) > 0
        and not quantity_has_bound(blob[max(0, match.start(1) - 35):match.start(1)], blob[match.end():])
        and not _COUNT_CHOICES_BEFORE.search(blob[max(0, match.start(1) - 20):match.start(1)])
    }
    count = next(iter(counts)) if len(counts) == 1 else None
    if count is not None and len(items) == 1:
        for item in items:
            if item.get("quantity") is None:
                item["quantity"] = count
            if item.get("unit_price") is None and discount_total is not None:
                item["unit_price"] = discount_total if price_is_per_unit else round(discount_total / count, 4)
    if explicit_unit_price is not None and price_is_per_unit:
        for item in items:
            if item.get("unit_price") is None:
                item["unit_price"] = explicit_unit_price
    return items


def _evidence_text(item: dict[str, Any], evidence: str) -> str:
    """Only the service's quoted line can establish anatomy, units or counts."""
    evidence_text = str(evidence or "")
    quoted = str(item.get("service_name_raw") or "").strip()
    if quoted and quoted.casefold() in evidence_text.casefold():
        return quoted
    return evidence_text


def _catalog_questions(item: dict[str, Any], evidence: str) -> list[dict[str, Any]]:
    """价格行的价格角色；价目行名称与归入的服务名不同时，再问它是否是具名小治疗。"""
    price = _positive(item.get("regular_price"))
    raw_name = str(item.get("service_name_raw") or item.get("service_name") or "").strip()
    if price is None or not raw_name:
        return []
    evidence_text = _evidence_text(item, evidence)
    line = evidence_text if evidence_text != str(evidence or "") else _price_window(evidence_text, price)
    questions = [price_role_question(line, price)]
    std_name = str(item.get("service_name") or "").strip()
    if std_name and raw_name.casefold() != std_name.casefold():
        questions.append(subtreatment_question(raw_name, std_name))
    return questions


def prefetch_catalog_items(items: list[dict[str, Any]], evidence: str, source_url: str) -> None:
    """一批价目行的问题合成一次请求，之后逐行判断时读缓存；来源网址不能作价目来源时不提问。"""
    if not is_catalog_ineligible_url(normalize_source_url(source_url)):
        answers([question for item in items for question in _catalog_questions(item, evidence)])


def normalize_service_catalog_item(
    item: dict[str, Any],
    *,
    source_url: str,
    evidence: str,
) -> ServiceCatalogDecision:
    """Normalize list-price rows before clinic_services upsert."""
    normalized = dict(item)
    source = normalize_source_url(source_url)
    if is_catalog_ineligible_url(source):
        return ServiceCatalogDecision(False, "ineligible_source_url")

    price = _positive(normalized.get("regular_price"))
    if price is None:
        return ServiceCatalogDecision(False, "missing_service_or_price")

    raw_name = str(normalized.get("service_name_raw") or normalized.get("service_name") or "").strip()
    if not raw_name:
        return ServiceCatalogDecision(False, "missing_service_or_price")

    replies = answers(_catalog_questions(normalized, evidence))
    role = replies[0]["choice"]
    if len(replies) > 1 and replies[1]["noul"] >= 0.5:
        return ServiceCatalogDecision(False, "named_subtreatment_not_unit_catalog")

    evidence_text = _evidence_text(normalized, evidence)
    from utils.offer_field_normalize import normalize_service_area
    claimed_area = normalize_service_area(normalized.get("service_area"))
    if claimed_area is None or claimed_area != normalize_service_area(evidence_text):
        normalized.pop("service_area", None)
    if role == MARKET_AVERAGE:
        return ServiceCatalogDecision(False, "market_average_not_clinic_price")

    unit_type = str(normalized.get("unit_type") or "").strip().lower() or None
    if unit_type == "others":
        unit_type = None
    if unit_type == "package":
        return ServiceCatalogDecision(False, "package_not_catalog_unit_price")
    if unit_type is not None and unit_type not in _VALID_CLINIC_SERVICE_UNITS:
        return ServiceCatalogDecision(False, "invalid_unit_type")
    if unit_type is not None and not re.search(r"\b" + re.escape(unit_type) + r"s?\b", evidence_text, re.IGNORECASE):
        unit_type = None

    if unit_type in {"session", "area", "treatment", "package"} or role == PROMOTIONAL:
        count, _upper = infer_unit_count(
            "\n".join(part for part in (raw_name, evidence_text) if part),
            price,
        )
        if count is not None and count >= 2:
            normalized["regular_price"] = round(price / count, 4)
            unit_type = "unit"
        elif unit_type in {"session", "area", "treatment"} and not _PER_UNIT_SIGNAL.search(evidence_text):
            return ServiceCatalogDecision(False, "non_unit_price_without_explicit_units")

    if unit_type is None and _PER_UNIT_SIGNAL.search(evidence_text):
        normalized["unit_type"] = "unit"
    else:
        normalized["unit_type"] = unit_type

    return ServiceCatalogDecision(True, "validated", normalized_item=normalized)


def prepare_service_catalog_write(
    item: dict[str, Any],
    *,
    source_url: str,
    evidence: str,
    existing_source_url: str | None = None,
) -> ServiceCatalogDecision:
    decision = normalize_service_catalog_item(item, source_url=source_url, evidence=evidence)
    if not decision.accepted or decision.normalized_item is None:
        return decision
    if existing_source_url is not None and not should_replace_source_url(existing_source_url, source_url):
        return ServiceCatalogDecision(False, "weaker_source_url_than_existing")
    return decision
