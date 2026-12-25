from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from utils.clinic_service_taxonomy import live_clinic_service_payload, service_name_enum_hint
from utils.clinic_services_db import fetch_service_row_by_enum
from utils.db_rows import ClinicServiceInsertRow
from utils.decision_questions import chosen
from utils.service_decisions import DERMAL_FILLER, NEUROTOXIN, injectable_question
from utils.schema_contract import TABLE_CLINIC_SERVICES
from utils.service_price_guard import (
    normalize_source_url,
    prepare_service_catalog_write,
    should_replace_source_url,
)

_VALID_UNIT_TYPES = frozenset(
    {
        "unit",
        "syringe",
        "vial",
        "treatment",
        "session",
        "area",
        "shot",
    }
)


def _normalize_unit_type(value: Any) -> str | None:
    unit_type = str(value or "").strip().lower() or None
    if unit_type in {"", "others"}:
        return None
    return unit_type if unit_type in _VALID_UNIT_TYPES else None


def _positive_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def offer_discount_price(offer: dict[str, Any]) -> float | None:
    return _positive_number(offer.get("discount_price"))


def offer_discount_percent(offer: dict[str, Any]) -> float | None:
    return _positive_number(offer.get("discount_percent"))


def offer_discount_amount(offer: dict[str, Any]) -> float | None:
    return _positive_number(offer.get("discount_amount"))


def is_promo_offer(offer: dict[str, Any]) -> bool:
    return (
        offer_discount_price(offer) is not None
        or offer_discount_percent(offer) is not None
        or offer_discount_amount(offer) is not None
    )


def offer_to_clinic_service_item(offer: dict[str, Any]) -> dict[str, Any] | None:
    """Map a list-price offer row to a clinic_services upsert payload."""
    value = offer.get("regular_price")
    if value is None:
        return None
    try:
        regular_price = float(value)
    except (TypeError, ValueError):
        return None
    if regular_price <= 0:
        return None

    items = offer.get("items") or []
    first = items[0] if items else {}
    from utils.offer_extraction_llm import canonicalize_service_name

    raw_text = str(offer.get("offer_raw_text") or "")
    service_name = (
        canonicalize_service_name(
            first.get("service_name"),
            first.get("service_area"),
            raw_text,
        )
        or "Others"
    )
    raw_name = str(first.get("service_name") or raw_text or service_name).strip()
    item: dict[str, Any] = {
        "service_name": service_name,
        "service_name_raw": raw_name,
        "regular_price": regular_price,
        "unit_type": _normalize_unit_type(first.get("unit_type")),
    }
    if first.get("service_category") is not None:
        item["service_category"] = first.get("service_category")
    if first.get("service_area") is not None:
        item["service_area"] = first.get("service_area")
    return item


_NEUROTOXIN_BRANDS = ("Botox", "Dysport", "Daxxify", "Xeomin", "Jeuveau", "Letybo")


def infer_service_name_for_item(
    *,
    offer_raw_text: str,
    quantity: Any = None,
    service_name: Any = None,
    item_name: Any = None,
    sibling_count: int = 1,
    is_package: bool = False,
) -> str:
    """Best-effort canonical service name for an offer item row.
    带数量的 item 文本没有写明唯一服务时，由决策模型按数量判断是肉毒素还是填充剂。"""
    from utils.offer_extraction_llm import canonicalize_service_name

    isolated = sibling_count > 1 or is_package
    text = _item_text(offer_raw_text, service_name, item_name, isolated)
    question = item_quantity_question(offer_raw_text=offer_raw_text, quantity=quantity, service_name=service_name,
                                      item_name=item_name, sibling_count=sibling_count, is_package=is_package)
    kind = chosen([question])[0] if question else None
    if kind == DERMAL_FILLER:
        return "Dermal Filler"
    name = "Neurotoxin" if kind == NEUROTOXIN else canonicalize_service_name(
        service_name, item_name, text if not isolated else item_name or service_name)
    if name == "Neurotoxin":
        for brand in _NEUROTOXIN_BRANDS:
            if brand.casefold() in text.casefold():
                return brand
    return name


def _item_text(offer_raw_text: Any, service_name: Any, item_name: Any, isolated: bool) -> str:
    return str(item_name or service_name or "") if isolated else str(offer_raw_text or "")


def item_quantity_question(
    *,
    offer_raw_text: str,
    quantity: Any = None,
    service_name: Any = None,
    item_name: Any = None,
    sibling_count: int = 1,
    is_package: bool = False,
) -> dict[str, Any] | None:
    """item 带数量、其文本不是恰好一个服务时的决策问题（数量是肉毒素单位还是填充剂支数）；不需要问时为 None。"""
    from utils.service_recognition import scan_services

    qty = _positive_number(quantity)
    text = _item_text(offer_raw_text, service_name, item_name, sibling_count > 1 or is_package)
    if qty is None or not text.strip() or len(scan_services(text)) == 1:
        return None
    return injectable_question(text, int(qty) if qty.is_integer() else qty)


def upsert_extracted_service(
    client: Any,
    *,
    business_id: int,
    item: dict[str, Any],
    source_url: str,
    evidence: str,
) -> dict[str, Any]:
    std_name = str(item.get("service_name") or "").strip()
    service_enum = service_name_enum_hint(std_name)
    normalized_url = normalize_source_url(source_url)
    result = {
        "business_id": business_id,
        "service_name": std_name,
        "source_url": normalized_url,
        "accepted": False,
        "reason": "skipped",
        "service_id": None,
        "action": "skipped",
    }

    if service_enum is None:
        result["reason"] = "unsupported_service_name"
        return result
    std_name = service_enum
    result["service_name"] = std_name

    existing = fetch_service_row_by_enum(client, business_id, std_name)
    catalog = prepare_service_catalog_write(
        item,
        source_url=normalized_url,
        evidence=evidence,
        existing_source_url=(existing or {}).get("source_url"),
    )
    if not catalog.accepted or catalog.normalized_item is None:
        result["reason"] = catalog.reason
        return result

    item = catalog.normalized_item
    result.update({"accepted": True, "reason": catalog.reason})

    price = item.get("regular_price")
    unit_type = _normalize_unit_type(item.get("unit_type"))
    if existing:
        service_id = int(existing["service_id"])
    else:
        insert_row: dict[str, Any] = {
            "business_id": business_id,
            "service_name": std_name,
            "regular_price": float(price),
            "unit_type": unit_type,
            "source_url": result["source_url"],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            insert_payload = ClinicServiceInsertRow.model_validate(
                live_clinic_service_payload(insert_row)
            ).to_api_dict()
        except ValidationError:
            return {**result, "accepted": False, "reason": "schema_invalid", "action": "skipped"}
        inserted = client.insert_rows(TABLE_CLINIC_SERVICES, [insert_payload])
        service_id = int(inserted[0]["service_id"])
        result.update({"service_id": service_id, "action": "inserted"})
        return result

    payload: dict[str, Any] = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if should_replace_source_url(existing.get("source_url"), normalized_url):
        payload["source_url"] = normalized_url
    if price is not None:
        payload["regular_price"] = float(price)
    if unit_type is not None:
        payload["unit_type"] = unit_type
    client.update_row(
        TABLE_CLINIC_SERVICES,
        {"service_id": f"eq.{service_id}"},
        live_clinic_service_payload(payload),
    )
    result.update({"service_id": service_id, "action": "updated"})
    return result
