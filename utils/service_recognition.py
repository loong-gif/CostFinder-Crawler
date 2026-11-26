from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Sequence

from utils.clinic_service_extraction import _normalize_unit_type, infer_service_name_for_item, item_quantity_question
from utils.clinic_service_taxonomy import (
    SERVICE_NAME_ENUM_VALUES, _SERVICE_NAME_ENUMS, _normalized_name, service_name_enum_hint)
from utils.offer_extraction_llm import _service_dictionary_indexes
from utils.service_decisions import prefetch, service_choices, unlisted_service_question, unlisted_services

# 通用服务名被同族具体名称覆盖时，只保留具体名称
SUBSUMED_BY = {
    "Neurotoxin": {"Botox", "Dysport", "Xeomin", "Jeuveau", "Daxxify", "Letybo", "Myobloc"},
    "Dermal Filler": {"Juvéderm", "Restylane", "Radiesse", "Belotero", "RHA Filler", "Skinvive", "Versa",
                      "Evolysse", "EZ Gel", "Sculptra"},
    "Microneedling": {"Morpheus8", "RF Microneedling", "SkinPen Microneedling", "Sylfirm X", "Microchanneling"},
    # Clear + Brilliant 常以「laser facial」宣传
    "Facial": {"Hydrafacial", "DiamondGlow", "Glo2 Facial", "Customized Facial", "Dermaplaning", "Clear + Brilliant"},
    "Chemical Peel": {"VI Peel", "Lunchtime Peel", "PRX Skin Perfecting", "Perfect Derma Peel", "CoolPeel"},
    "Laser Treatment": {"CO2 Laser", "Halo Laser", "Moxi Laser", "Picoway", "Vbeam", "ClearSilk", "Laser Genesis",
                        "Fraxel", "Clear + Brilliant", "Pearl Fractional"},
    "Skin Tightening": {"Ultherapy", "Thermage", "HIFU", "Sofwave", "Tixel", "Forma", "Morpheus8"},
    "Body Contouring": {"CoolSculpting", "Emsculpt", "Lipo Dissolve"},
}

UNIT_TYPE_WORDS = {"unit": "unit", "units": "unit", "syringe": "syringe", "syringes": "syringe",
                   "vial": "vial", "vials": "vial", "session": "session", "sessions": "session",
                   "area": "area", "areas": "area", "shot": "shot", "shots": "shot"}


@lru_cache(maxsize=1)
def _scan_keys() -> list[tuple[str, str]]:
    """别名与枚举名（规范化后）到枚举值的映射，按键长度降序。"""
    keys: dict[str, str] = {key: value for key, value in _SERVICE_NAME_ENUMS.items() if key}
    for alias, canonical in _service_dictionary_indexes()["alias_by_normalized"].items():
        hint = service_name_enum_hint(canonical)
        key = _normalized_name(alias)
        if hint is not None and key:
            keys.setdefault(key, hint)
    return sorted(keys.items(), key=lambda pair: len(pair[0]), reverse=True)


@lru_cache(maxsize=1)
def _scan_patterns() -> list[tuple[re.Pattern[str], str]]:
    return [(re.compile(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])"), value) for key, value in _scan_keys()]


def scan_services(text: Any) -> set[str]:
    """文本中出现的全部枚举服务名；长键优先，已匹配区间不再重复匹配，通用名被同族具体名覆盖。"""
    normalized = _normalized_name(text)
    if not normalized:
        return set()
    consumed = [False] * len(normalized)
    found: set[str] = set()
    for pattern, value in _scan_patterns():
        for match in pattern.finditer(normalized):
            if any(consumed[match.start():match.end()]):
                continue
            for index in range(match.start(), match.end()):
                consumed[index] = True
            found.add(value)
    return {name for name in found if not (SUBSUMED_BY.get(name, set()) & found)}


def item_unit_type(item_name: Any) -> str | None:
    """item_name 中可确认的计量单位；出现多种不同单位时不确认。"""
    words = re.findall(r"[a-z]+", str(item_name or "").casefold())
    found = {UNIT_TYPE_WORDS[word] for word in words if word in UNIT_TYPE_WORDS}
    return _normalize_unit_type(next(iter(found))) if len(found) == 1 else None


def _scan_decision(*, item_name: Any, offer_raw_text: str, sibling_count: int, is_package: bool) -> dict[str, Any] | None:
    """别名扫描得出的识别结果；item 与原文都没有命中服务名时为 None。"""
    in_item = scan_services(item_name)
    if len(in_item) == 1:
        return {"service_name": next(iter(in_item)), "basis": "deterministic", "reason": "item_name"}
    if len(in_item) > 1:
        return {"service_name": None, "basis": "unresolved", "reason": "multiple_services_in_item",
                "candidates": sorted(in_item)}
    if sibling_count > 1 or is_package:
        return None
    in_text = scan_services(offer_raw_text)
    if len(in_text) == 1:
        return {"service_name": next(iter(in_text)), "basis": "deterministic", "reason": "offer_raw_text"}
    if len(in_text) > 1:
        return {"service_name": None, "basis": "unresolved", "reason": "multiple_services_in_offer_text",
                "candidates": sorted(in_text)}
    return None


def _quantity_decision(*, item_name: Any, offer_raw_text: str, quantity: Any, sibling_count: int,
                       is_package: bool) -> dict[str, Any] | None:
    """单 item offer 按数量判断的肉毒素或填充剂（utils/clinic_service_extraction.infer_service_name_for_item）。"""
    if sibling_count > 1 or is_package:
        return None
    inferred = service_name_enum_hint(infer_service_name_for_item(
        offer_raw_text=offer_raw_text, quantity=quantity, item_name=item_name,
        sibling_count=sibling_count, is_package=is_package))
    if inferred is not None and inferred != "Others":
        return {"service_name": inferred, "basis": "deterministic", "reason": "item_quantity"}
    return None


def recognize_deterministic(*, item_name: Any, offer_raw_text: str, quantity: Any, sibling_count: int,
                            is_package: bool) -> dict[str, Any]:
    """确定性识别。返回 {service_name, basis, reason}；basis 为 deterministic / needs_decision / unresolved。
    别名扫描与数量判断都没有结果时，item 是服务枚举里没有的具体治疗或设备则保持未关联，不选近似值；
    否则交给决策模型在枚举内选择（resolve_services）。"""
    found = _scan_decision(item_name=item_name, offer_raw_text=offer_raw_text, sibling_count=sibling_count,
                           is_package=is_package)
    found = found or _quantity_decision(item_name=item_name, offer_raw_text=offer_raw_text, quantity=quantity,
                                        sibling_count=sibling_count, is_package=is_package)
    if found:
        return found
    if unlisted_services([(item_name, offer_raw_text)], SERVICE_NAME_ENUM_VALUES)[0]:
        return {"service_name": None, "basis": "unresolved", "reason": "service_not_in_enum"}
    reason = "no_match_in_multi_item_offer" if sibling_count > 1 or is_package else "no_match"
    return {"service_name": None, "basis": "needs_decision", "reason": reason}


def prefetch_recognition(rows: list[dict[str, Any]]) -> None:
    """一批 item（recognize_deterministic 的参数）的决策问题分两轮合成请求：先问数量，再问枚举外的服务。"""
    pending = [row for row in rows if _scan_decision(
        item_name=row["item_name"], offer_raw_text=row["offer_raw_text"], sibling_count=row["sibling_count"],
        is_package=row["is_package"]) is None]
    prefetch([question for row in pending if row["sibling_count"] <= 1 and not row["is_package"]
              and (question := item_quantity_question(offer_raw_text=row["offer_raw_text"], quantity=row["quantity"],
                                                      item_name=row["item_name"]))])
    prefetch([unlisted_service_question(row["item_name"], row["offer_raw_text"], SERVICE_NAME_ENUM_VALUES)
              for row in pending if _quantity_decision(**row) is None])


def resolve_services(requests: list[dict[str, Any]], enum_values: Sequence[str]) -> dict[int, str]:
    """确定性规则判不出的 item 由决策模型在服务枚举内选一个，或答 SERVICE_NONE / SERVICE_MULTIPLE。
    requests 的元素为 {index: offer_item_id, item_name, offer_raw_text}；返回 {offer_item_id: 选项}。"""
    choices = service_choices([(request["item_name"], request["offer_raw_text"]) for request in requests],
                              enum_values, SUBSUMED_BY)
    return {request["index"]: choice for request, choice in zip(requests, choices)}
