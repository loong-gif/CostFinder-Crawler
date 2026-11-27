# 买赠（BOGO）里同一服务可以同时有购买项与赠送项；两份付费项仍视为重复。
from __future__ import annotations

import re

from utils.monitor_price_plan_common import _text
from utils.offer_evidence_validator import stated_paid_and_delivered

_BOGO = re.compile(
    r"\bbogo\b|\bbuy\b.+\bget\b|\bpurchase\b.+\b(?:get|receive)\b|"
    r"\bget\s+(?:a\s+)?(?:free|complimentary)\b|\bcomplimentary\b",
    re.I,
)
_FREE_NAME = re.compile(r"\b(?:free|complimentary|gifted|bonus)\b", re.I)
_PAID_NAME = re.compile(r"\b(?:buy|purchase|paid|purchased)\b", re.I)


def _item_fulfillment_role(item: dict) -> str | None:
    """paid / free：买赠里同一服务的两个 item 用角色区分，不新增数据库字段。"""
    explicit = item.get("fulfillment_role") or item.get("item_role") or item.get("role")
    if explicit in {"paid", "purchase", "buy"}:
        return "paid"
    if explicit in {"free", "gift", "complimentary", "get"}:
        return "free"
    if item.get("is_free") is True or item.get("complimentary") is True:
        return "free"
    name = str(item.get("item_name") or "")
    if _FREE_NAME.search(name):
        return "free"
    if _PAID_NAME.search(name):
        return "paid"
    return None


def _same_service_bogo(offer: dict) -> bool:
    text = str(offer.get("offer_raw_text") or "")
    return stated_paid_and_delivered(text) is not None or bool(_BOGO.search(text))


def _item_keys(items: list[dict], offer: dict) -> list[tuple]:
    bogo = _same_service_bogo(offer)
    roles = [_item_fulfillment_role(item) if bogo else None for item in items]
    bases = [item["service_id"] if item["service_id"] is not None else _text(item["item_name"]) for item in items]
    if bogo and len(items) == 2 and bases[0] == bases[1]:
        if roles[0] is None and roles[1] is None:
            roles = ["paid", "free"]
        elif roles[0] is None and roles[1] is not None:
            roles[0] = "free" if roles[1] == "paid" else "paid"
        elif roles[1] is None and roles[0] is not None:
            roles[1] = "free" if roles[0] == "paid" else "paid"
    return list(zip(bases, roles))

