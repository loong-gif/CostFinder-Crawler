"""Cross-source duplicate checks for promotion offers.

Membership offers are the canonical owner of benefits that are repeated on a
promotion page. This module only compares an already-normalized promotion
candidate with active membership offers for the same business; it does not
change offer identity or membership extraction.
"""
from __future__ import annotations

from typing import Any, Mapping

from utils.decision_questions import answers, customer_flag_question, holds
from utils.offer_extraction_llm import canonicalize_service_name
from utils.offer_fingerprint import normalize_service_name
from utils.schema_contract import TABLE_PROMO_OFFER_MASTER


_PRICE_FIELDS = ("discount_price", "discount_percent", "discount_amount")
_MEMBERSHIP_OFFER_SELECT = (
    "id,business_id,membership_plan_id,regular_price,discount_price,discount_percent,"
    "discount_amount,price_model,is_package,is_membership_required,is_new_customer_required,conditions,offer_raw_text,"
    "promo_offer_items(item_name,service_id,delivered_units,unit_price)"
)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalized_item_identity(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    canonical = canonicalize_service_name(raw)
    if canonical and canonical != "Others":
        raw = canonical
    return normalize_service_name(raw)


def same_items(
    candidate_items: Any,
    existing_items: Any,
    *,
    service_names: Mapping[int, str] | None = None,
) -> bool:
    def composition(items):
        return sorted((
            _normalized_item_identity(item.get("item_name") or item.get("service_name")
                or (service_names or {}).get(item.get("service_id"))),
            _number(item.get("delivered_units", item.get("quantity"))),
            str(item.get("unit_type") or ""), _number(item.get("unit_price")))
            for item in items or [] if isinstance(item, Mapping))
    return bool(candidate_items) and composition(candidate_items) == composition(existing_items)


def same_offer_value(candidate: Mapping[str, Any], existing: Mapping[str, Any]) -> bool:
    """Compare every price field that either offer actually provides."""
    compared = False
    for field in _PRICE_FIELDS:
        candidate_value = _number(candidate.get(field))
        existing_value = _number(existing.get(field))
        if candidate_value is None and existing_value is None:
            continue
        compared = True
        if candidate_value is None or existing_value is None:
            return False
        if abs(candidate_value - existing_value) > 0.011:
            return False
    return compared


def _condition_texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    texts = (" ".join(str(raw or "").split()).strip(" .,:;-") for raw in value)
    return [text for text in texts if text]


def _material_conditions(value: Any) -> set[str]:
    """条件里只重述「须为会员」或「仅限新客」的不算实质条款：这两点已由布尔字段比较（决策模型判断）。"""
    texts = _condition_texts(value)
    return {text.casefold() for text, flag_only in zip(texts, holds([customer_flag_question(text) for text in texts]))
            if not flag_only}


def _prefetch_conditions(rows: list[Mapping[str, Any]]) -> None:
    answers([customer_flag_question(text) for row in rows for text in _condition_texts(row.get("conditions"))])


def no_material_term_conflict(candidate: Mapping[str, Any], existing: Mapping[str, Any]) -> bool:
    if any(candidate.get(field) != existing.get(field) for field in
           ("is_membership_required", "is_new_customer_required", "is_package")):
        return False

    candidate_model = str(candidate.get("price_model") or "").strip()
    existing_model = str(existing.get("price_model") or "").strip()
    if candidate_model and existing_model and candidate_model != existing_model:
        return False

    candidate_terms = _material_conditions(candidate.get("conditions"))
    existing_terms = _material_conditions(existing.get("conditions"))
    # A promotion page often repeats only the price line and omits the
    # membership plan's own enrollment terms. That is not a conflict. When
    # both sources state material terms, they must agree.
    if candidate.get("conditions") is None or existing.get("conditions") is None:
        return candidate.get("conditions") is existing.get("conditions")
    return candidate_terms == existing_terms


def _service_name_fallbacks(client: Any, rows: list[dict[str, Any]], business_id: int) -> dict[int, str]:
    service_ids = {
        int(item["service_id"])
        for row in rows
        for item in row.get("promo_offer_items") or []
        if isinstance(item, Mapping)
        and not str(item.get("item_name") or "").strip()
        and item.get("service_id") is not None
    }
    if not service_ids:
        return {}
    services = client.fetch_rows(
        "clinic_services",
        "service_id,business_id,service_name",
        filters={
            "business_id": f"eq.{int(business_id)}",
            "service_id": f"in.({','.join(str(value) for value in sorted(service_ids))})",
        },
        limit=len(service_ids),
    )
    return {
        int(row["service_id"]): str(row.get("service_name") or "")
        for row in services
        if row.get("service_id") is not None
        and int(row.get("business_id") or business_id) == int(business_id)
    }


def find_matching_membership_offer(
    client: Any,
    *,
    business_id: int,
    candidate_master: Mapping[str, Any],
    candidate_items: Any,
) -> dict[str, Any] | None:
    """Return the canonical membership offer when the candidate is a duplicate."""
    # A price/name coincidence cannot establish that two sources describe the
    # same tier. Require the relationship already resolved by the caller.
    plan_id = candidate_master.get("membership_plan_id")
    if plan_id is None or candidate_master.get("is_membership_required") is not True:
        return None
    rows = client.fetch_rows(
        TABLE_PROMO_OFFER_MASTER,
        _MEMBERSHIP_OFFER_SELECT,
        filters={
            "business_id": f"eq.{int(business_id)}",
            "membership_plan_id": f"eq.{int(plan_id)}",
            "is_active": "eq.true",
        },
        limit=1000,
        order="id.asc",
    )
    service_names = _service_name_fallbacks(client, rows, business_id)
    _prefetch_conditions([candidate_master, *rows])
    matches = []
    for existing in rows:
        if int(existing.get("business_id") or business_id) != int(business_id):
            continue
        if not same_items(candidate_items, existing.get("promo_offer_items"), service_names=service_names):
            continue
        if not same_offer_value(candidate_master, existing):
            continue
        if not no_material_term_conflict(candidate_master, existing):
            continue
        if candidate_master.get("regular_price") != existing.get("regular_price"):
            continue
        from utils.offer_fingerprint import normalize_offer_raw_text
        if normalize_offer_raw_text(candidate_master.get("offer_raw_text")) != normalize_offer_raw_text(existing.get("offer_raw_text")):
            continue
        matches.append(existing)
    return matches[0] if len(matches) == 1 else None
