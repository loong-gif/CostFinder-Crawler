# 同一服务在一条优惠里只能有一行 promo_offer_items。买赠也是如此：拆成付费项与赠送项视为抽错。
from __future__ import annotations

import re

from utils.monitor_price_plan_common import _text

_FULFILLMENT = re.compile(
    r"\b(?:free|complimentary|gifted|bonus|bought|purchased|paid|buy|purchase)\b",
    re.I,
)


def _core_service_name(name: str) -> str:
    return _text(_FULFILLMENT.sub(" ", name)) or _text(name)


def _item_service_key(item: dict, raw: dict | None = None) -> tuple:
    raw = raw or {}
    service_id = item.get("service_id")
    if service_id is None:
        service_id = raw.get("service_id")
    if service_id is not None:
        return ("id", service_id)
    name = raw.get("service_name") or item.get("service_name") or item.get("item_name") or raw.get("item_name")
    return ("name", _core_service_name(str(name or "")))


def _item_keys(items: list[dict], offer: dict, raw_items: list[dict] | None = None) -> list[tuple]:
    raw_items = raw_items if raw_items is not None else offer.get("items") or []
    if len(raw_items) != len(items):
        raw_items = [{}] * len(items)
    return [_item_service_key(item, raw) for item, raw in zip(items, raw_items)]
