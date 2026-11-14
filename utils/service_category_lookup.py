"""Infer and normalize promo_offer_master.service_category."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from utils.align_service_names import infer_alignment, prefetch_alignments
from utils.service_decisions import (
    UNKNOWN_CATEGORY, category_heading_question, category_headings, prefetch, service_categories,
    service_category_question)

# Canonical taxonomy — aligned to promo_offer_master dominant values.
CANONICAL_SERVICE_CATEGORIES: Tuple[str, ...] = (
    "Fillers & Other Injectables",
    "Neurotoxins",
    "Facial",
    "Microneedling",
    "Laser Hair Removal",
    "Skin Treatments",
    "Package",
    "Others",
    "Laser",
    "Skincare Product",
    "Permanent Makeup",
    "Nail Services",
    "Chemical Peel",
    "Laser Tattoo Removal",
    "Body",
    "Gift Card",
    "Massage",
    "Acupuncture",
    "Ultherapy",
    "New Guest Offers",
    "CoolSculpting",
    "Hair Restoration",
    "Waxing",
    "Spa",
    "Add-on",
)

_CANONICAL_BY_FOLD: Dict[str, str] = {c.casefold(): c for c in CANONICAL_SERVICE_CATEGORIES}

# Legacy / pipeline / LLM shorthand -> canonical master category.
_CATEGORY_ALIASES: Dict[str, str] = {
    # Neurotoxins
    "neurotoxin": "Neurotoxins",
    "neuromodulators": "Neurotoxins",
    "botox": "Neurotoxins",
    "dysport": "Neurotoxins",
    # Fillers & injectables
    "dermal filler": "Fillers & Other Injectables",
    "fillers": "Fillers & Other Injectables",
    "filler": "Fillers & Other Injectables",
    "lip filler": "Fillers & Other Injectables",
    "sculptra": "Fillers & Other Injectables",
    "kybella": "Fillers & Other Injectables",
    "skinvive": "Fillers & Other Injectables",
    "threads": "Fillers & Other Injectables",
    "fillers & other injectables": "Fillers & Other Injectables",
    # Facial / skin
    "facials": "Facial",
    "facial treatment": "Facial",
    "skincare products": "Skincare Product",
    "skincare": "Skincare Product",
    "skin care": "Skincare Product",
    "retail": "Skincare Product",
    "skin": "Skin Treatments",
    "skin rejuvenation": "Skin Treatments",
    "skin resurfacing": "Skin Treatments",
    "skin tightening": "Skin Treatments",
    "acne treatment": "Skin Treatments",
    "lifting": "Skin Treatments",
    "full face": "Skin Treatments",
    # Microneedling / devices
    "morpheus8": "Microneedling",
    # Laser
    "laser treatment": "Laser",
    "laser treatments": "Laser",
    "laser skin rejuvenation": "Laser",
    "laser hair removal": "Laser Hair Removal",
    # Chemical peel
    "chemical peels": "Chemical Peel",
    # Package / misc buckets
    "packages": "Package",
    "package": "Package",
    "other": "Others",
    "treatment": "Others",
    "treatments": "Others",
    "therapy": "Others",
    "wellness": "Others",
    "wellness services": "Others",
    "weight loss": "Others",
    "consultation": "Others",
    "promotion": "Others",
    "loyalty reward": "Others",
    "treatment credit": "Others",
    "massages": "Massage",
    "pedicure": "Nail Services",
    "nail repair": "Nail Services",
    "body contouring": "Body",
    # Firecrawl / vision shorthand
    "membership": "Others",
    "memberships": "Others",
}

# Firecrawl enum values not already canonical in master.
FIRECRAWL_CATEGORY_MAP: Dict[str, str] = {
    "fillers": "Fillers & Other Injectables",
    "skin": "Skin Treatments",
    "skincare": "Skincare Product",
    "other": "Others",
}

# ponytail: Injectables removed from taxonomy; split into Neurotoxins vs Fillers only.
_INJECTABLES_FOLD = "injectables"
_INJECTABLE_SPLIT_TARGETS = frozenset({"Neurotoxins", "Fillers & Other Injectables"})

MASTER_CATEGORY_PROMPT = ", ".join(CANONICAL_SERVICE_CATEGORIES)

# align_service_names aligned_service_category -> master column values
_ALIGNED_TO_MASTER: Dict[str, str] = {
    "neurotoxin": "Neurotoxins",
    "filler": "Fillers & Other Injectables",
    "filler_or_other_injectable": "Fillers & Other Injectables",
    "biostimulator": "Fillers & Other Injectables",
    "skin_booster": "Fillers & Other Injectables",
    "regenerative": "Skin Treatments",
    "thread_lift": "Fillers & Other Injectables",
    "fat_dissolver": "Fillers & Other Injectables",
    "filler_dissolver": "Fillers & Other Injectables",
    "injectable_other": "Fillers & Other Injectables",
    "steroid": "Fillers & Other Injectables",
    "vascular": "Fillers & Other Injectables",
    "mixed": "Others",
}

# Canonical service_name -> category (matches populated master rows where possible)
_EXACT_SERVICE_NAME_CATEGORY: Dict[str, str] = {
    "Botox": "Neurotoxins",
    "Dysport": "Neurotoxins",
    "Daxxify": "Neurotoxins",
    "Letybo": "Neurotoxins",
    "Neurotoxin": "Neurotoxins",
    "Xeomin": "Neurotoxins",
    "Jeuveau": "Neurotoxins",
    "Newtox": "Neurotoxins",
    "Lip Flip": "Neurotoxins",
    "Chin Tox": "Neurotoxins",
    "Dermal Filler": "Fillers & Other Injectables",
    "Dermal Fillers": "Fillers & Other Injectables",
    "Lip Filler": "Fillers & Other Injectables",
    "Under Eye Filler": "Fillers & Other Injectables",
    "Chin Filler": "Fillers & Other Injectables",
    "Nose Filler": "Fillers & Other Injectables",
    "Filler": "Fillers & Other Injectables",
    "Sculptra": "Fillers & Other Injectables",
    "Injected Sculptra": "Fillers & Other Injectables",
    "Kybella": "Fillers & Other Injectables",
    "Skinvive": "Fillers & Other Injectables",
    "SkinVive": "Fillers & Other Injectables",
    "SKINVIVE": "Fillers & Other Injectables",
    "PRP": "Skin Treatments",
    "PRF": "Skin Treatments",
    "Microneedling": "Microneedling",
    "RF Microneedling": "Microneedling",
    "SkinPen Microneedling": "Microneedling",
    "Morpheus8": "Microneedling",
    "Laser Hair Removal": "Laser Hair Removal",
    "Hydrafacial": "Facial",
    "Deluxe HydraFacial": "Facial",
    "Facial": "Facial",
    "Chemical Peel": "Chemical Peel",
    "Chemical Peels": "Chemical Peel",
    "IPL Photofacial": "Laser",
    "Ultherapy": "Skin Treatments",
    "CoolSculpting": "Body",
    "Forma": "Skin Treatments",
    "Package": "Package",
    "Others": "Others",
    "Brow Touch Up": "Permanent Makeup",
    "Lip Blush Touch Up": "Permanent Makeup",
    "IV Therapy": "Others",
    "NAD+ IV Therapy": "Others",
}

_CONF_RANK = {"low": 1, "medium": 2, "high": 3}


def _fold_key(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _is_deprecated_injectables(raw: Any) -> bool:
    return _fold_key(str(raw or "")) == _INJECTABLES_FOLD


def remap_injectables_category(service_name: str) -> str:
    """Split deprecated Injectables bucket into Neurotoxins or Fillers & Other Injectables."""
    category, _, _ = infer_service_category_for_offer(
        {"service_name": service_name, "service_category": ""},
        min_confidence="low",
    )
    if category in _INJECTABLE_SPLIT_TARGETS:
        return category
    return "Fillers & Other Injectables"


def _dictionary_category(text: str) -> Optional[str]:
    key = _fold_key(text)
    return _CANONICAL_BY_FOLD.get(key) or _CATEGORY_ALIASES.get(key) or FIRECRAWL_CATEGORY_MAP.get(key)


def _undecided_category_label(raw: Any) -> str:
    """词典无法解析、需要问决策模型的类别文字；空串表示不需要问。"""
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text or _fold_key(text) == _INJECTABLES_FOLD or _dictionary_category(text):
        return ""
    return text


def normalize_service_category(raw: Any) -> Optional[str]:
    """Map raw category text to canonical master taxonomy; None when empty.
    词典之外的类别文字是营销标题、护肤目标或推荐商品栏目时归入 Others（决策模型判断），其余为 None。"""
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text or _fold_key(text) == _INJECTABLES_FOLD:
        return None
    category = _dictionary_category(text)
    if category:
        return category
    return "Others" if category_headings([text])[0] else None


def resolve_service_category(
    service_name: str = "",
    raw_category: Any = "",
    *,
    sibling_index: Optional[Mapping[str, str]] = None,
    min_confidence: str = "medium",
) -> Tuple[Optional[str], str, str]:
    """Normalize explicit category, else infer from service_name."""
    if _is_deprecated_injectables(raw_category):
        target = remap_injectables_category(service_name)
        return target, "injectables_split", "medium"

    normalized = normalize_service_category(raw_category)
    if normalized:
        return normalized, "normalized", "high"

    return infer_service_category_for_offer(
        {"service_name": service_name, "service_category": raw_category},
        sibling_index=sibling_index,
        min_confidence=min_confidence,
    )


def build_service_name_category_index(
    rows: List[Mapping[str, Any]],
) -> Dict[str, str]:
    """Most common non-empty service_category per exact service_name."""
    counts: Dict[str, Counter[str]] = {}
    for row in rows:
        name = str(row.get("service_name") or "").strip()
        category = str(row.get("service_category") or "").strip()
        if not name or not category:
            continue
        if _is_deprecated_injectables(category):
            canonical = remap_injectables_category(name)
        else:
            canonical = normalize_service_category(category) or category
        counts.setdefault(name, Counter())[canonical] += 1
    return {name: counter.most_common(1)[0][0] for name, counter in counts.items()}


def infer_service_category(
    service_name: str,
    source_category: str = "",
    *,
    sibling_index: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], str, str]:
    """Return (category, method, confidence). category is None when unresolved."""
    name = str(service_name or "").strip()
    if not name:
        return None, "empty_name", "low"

    if sibling_index and name in sibling_index:
        return normalize_service_category(sibling_index[name]) or sibling_index[name], "sibling_mode", "high"

    if name in _EXACT_SERVICE_NAME_CATEGORY:
        return _EXACT_SERVICE_NAME_CATEGORY[name], "exact_name", "high"

    aligned = _aligned_category(name, source_category)
    if aligned:
        return aligned

    # 品牌词典与对齐都不能确定单一类别：决策模型在标准类别中选择
    category = service_categories([name])[0]
    if category != UNKNOWN_CATEGORY:
        return category, "decision", "medium"

    existing = normalize_service_category(source_category)
    if existing:
        return existing, "source_category", "medium"

    return None, "unresolved", "low"


def _aligned_category(name: str, source_category: str) -> Optional[Tuple[Optional[str], str, str]]:
    """对齐结果给出的类别：非服务名称返回 (None, nonservice:…)；单一类别返回主表类别；跨类别或未知时为 None。"""
    alignment = infer_alignment(name, source_category or "")
    aligned = str(alignment.get("aligned_service_category") or "").strip()
    conf = str(alignment.get("alignment_confidence") or "low")
    if aligned.startswith("nonservice_"):
        return None, f"nonservice:{aligned}", conf
    master = _ALIGNED_TO_MASTER.get(aligned) if aligned != "mixed" else None
    return (master, "infer_alignment", conf) if master else None


def prefetch_service_categories(
    entries: Sequence[Tuple[str, Any]],
    *,
    sibling_index: Optional[Mapping[str, str]] = None,
) -> None:
    """一批 (service_name, raw_category)：类别文字、名称对齐与类别问题分轮合成请求，之后逐条解析时读缓存。"""
    prefetch([category_heading_question(label) for label in
              dict.fromkeys(filter(None, (_undecided_category_label(raw) for _, raw in entries)))])
    pending = list(dict.fromkeys(
        (name, str(raw or "")) for name, raw in ((str(name or "").strip(), raw) for name, raw in entries)
        if name and not _is_deprecated_injectables(raw) and not normalize_service_category(raw)
        and not (sibling_index and name in sibling_index) and name not in _EXACT_SERVICE_NAME_CATEGORY))
    prefetch_alignments([name for name, _ in pending])
    prefetch([service_category_question(name) for name, raw in pending if _aligned_category(name, raw) is None])


def infer_service_category_for_offer(
    offer: Mapping[str, Any],
    *,
    sibling_index: Optional[Mapping[str, str]] = None,
    min_confidence: str = "medium",
) -> Tuple[Optional[str], str, str]:
    """Infer category for an offer dict; respects min_confidence threshold."""
    category, method, confidence = infer_service_category(
        str(offer.get("service_name") or ""),
        str(offer.get("service_category") or ""),
        sibling_index=sibling_index,
    )
    if category is None:
        return None, method, confidence
    if _CONF_RANK.get(confidence, 0) < _CONF_RANK.get(min_confidence, 2):
        return None, f"below_{min_confidence}:{method}", confidence
    return category, method, confidence
