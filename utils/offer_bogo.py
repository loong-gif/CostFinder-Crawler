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


def _item_service_key(item: dict, accepted_name: str | None) -> tuple:
    """一行的服务键：解析出的 service_id；没有时用已接受的服务名提示（原文支持的 service_name），再退回 item_name。
    解析时丢掉的提示（原文不支持的 service_name、没有对上目录的 service_id）不参与判断。"""
    service_id = item.get("service_id")
    if service_id is not None:
        return ("id", service_id)
    name = accepted_name or item["item_name"]
    return ("name", _core_service_name(str(name or "")))
