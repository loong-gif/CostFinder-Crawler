from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, NamedTuple, Sequence

from utils.service_decisions import (
    DERMAL_FILLER, NEUROTOXIN, SERVICE, injectable_question, injectable_kinds, prefetch, service_name_kind_question,
    service_name_kinds)


class MatchRule(NamedTuple):
    entity: str
    category: str
    pattern: re.Pattern[str]


ENTITY_RULES: List[MatchRule] = [
    MatchRule("Botox", "neurotoxin", re.compile(r"\bbotox\b", re.IGNORECASE)),
    MatchRule("Dysport", "neurotoxin", re.compile(r"\bdysport\b", re.IGNORECASE)),
    MatchRule("Xeomin", "neurotoxin", re.compile(r"\bxeomin\b", re.IGNORECASE)),
    MatchRule("Jeuveau", "neurotoxin", re.compile(r"\bjeuveau\b|\bjeaveau\b", re.IGNORECASE)),
    MatchRule("Daxxify", "neurotoxin", re.compile(r"\bdaxxify\b", re.IGNORECASE)),
    MatchRule("Letybo", "neurotoxin", re.compile(r"\bletybo\b", re.IGNORECASE)),
    MatchRule("Newtox", "neurotoxin", re.compile(r"\bnewtox\b", re.IGNORECASE)),
    MatchRule(
        "Neurotoxin",
        "neurotoxin",
        re.compile(r"\bneurotox(?:in|ins?)\b|\btox\b|\bwrinkle relaxers?\b", re.IGNORECASE),
    ),
    MatchRule("Juvederm", "filler", re.compile(r"\bjuvederm\b|\bvoluma\b|\bvolux\b|\bvolbella\b|\bvollure\b", re.IGNORECASE)),
    MatchRule("Restylane", "filler", re.compile(r"\brestylane\b|\bkysse\b|\bdefyne\b|\brefyne\b|\blyft\b|\bsilk\b|\bcontour\b", re.IGNORECASE)),
    MatchRule("RHA", "filler", re.compile(r"\brha\b", re.IGNORECASE)),
    MatchRule("Revanesse Versa", "filler", re.compile(r"\brevanesse\b|\bversa\b", re.IGNORECASE)),
    MatchRule("Belotero", "filler", re.compile(r"\bbelotero\b", re.IGNORECASE)),
    MatchRule("Dermal Filler", "filler", re.compile(r"\bfiller\b|\bfillers\b|\blip augmentation\b|\blip plump\b|\bbiofiller\b|\bfacial balancing\b|\bliquid facelift\b|\bnose job\b", re.IGNORECASE)),
    MatchRule("Sculptra", "biostimulator", re.compile(r"\bsculptra\b|\bcollagen stimulator\b|\bcollagen booster\b|\bcollagen restore\b", re.IGNORECASE)),
    MatchRule("Radiesse", "biostimulator", re.compile(r"\bradiesse\b", re.IGNORECASE)),
    MatchRule("SkinVive", "skin_booster", re.compile(r"\bskinvive\b", re.IGNORECASE)),
    MatchRule("PRF", "regenerative", re.compile(r"\bprf\b|\bez[\s-]*gel\b|\bezgel\b|platelet rich fibrin", re.IGNORECASE)),
    MatchRule("PRP", "regenerative", re.compile(r"\bprp\b|platelet rich plasma", re.IGNORECASE)),
    MatchRule("PRFM", "regenerative", re.compile(r"\bprfm\b", re.IGNORECASE)),
    MatchRule("Exosome", "regenerative", re.compile(r"\bexosome\b", re.IGNORECASE)),
    MatchRule("Kybella", "fat_dissolver", re.compile(r"\bkybella\b|\bdeoxycholic acid\b", re.IGNORECASE)),
    MatchRule("Phat Potion", "fat_dissolver", re.compile(r"\bphat potion\b", re.IGNORECASE)),
    MatchRule("PDO Threads", "thread_lift", re.compile(r"\bpdo\b|\bthreads?\b|\bthread lift\b|\bcat eye\b", re.IGNORECASE)),
    MatchRule("Hyaluronidase", "filler_dissolver", re.compile(r"\bhyaluronidase\b|\bhylenex\b|\bdissolv(?:e|ing|er)\b", re.IGNORECASE)),
    MatchRule("Kenalog", "steroid", re.compile(r"\bkenalog\b|\bsteroid scar\b", re.IGNORECASE)),
    MatchRule("Sclerotherapy", "vascular", re.compile(r"\bsclerotherapy\b|\bvein injection\b", re.IGNORECASE)),
    MatchRule("Injectable Treatment", "injectable_other", re.compile(r"\binjectables?\b|\binjectable hydrator\b|\bheeltox\b", re.IGNORECASE)),
]

EXACT_NAME_MAP: Dict[str, str] = {
    "botox": "Botox",
    "botox/ dysport": "Botox/Dysport",
    "botox / dysport": "Botox/Dysport",
    "botox/dysport": "Botox/Dysport",
    "jeuveau": "Jeuveau",
    "jeaveau": "Jeuveau",
    "lip fillers": "Lip Fillers",
    "lip filler": "Lip Filler",
    "under eye filler": "Under Eye Filler",
    "undereye filler": "Under Eye Filler",
    "xeomin - 40 units": "Xeomin - 40 Units",
    "wrinkle relaxers": "Wrinkle Relaxers",
    "wrinkle relaxer injectables": "Wrinkle Relaxer Injectables",
    "skinvivetm": "SkinVive",
}

TEXT_REPLACEMENTS = [
    (re.compile(r"[®©]"), ""),
    (re.compile(r"\bTM\b", re.IGNORECASE), ""),
    (re.compile(r"JUV[ÉE]DERM", re.IGNORECASE), "Juvederm"),
    (re.compile(r"Juverderm", re.IGNORECASE), "Juvederm"),
    (re.compile(r"Juvderm", re.IGNORECASE), "Juvederm"),
    (re.compile(r"\bSKINVIVE\b", re.IGNORECASE), "SkinVive"),
    (re.compile(r"\bXEOMIN\b", re.IGNORECASE), "Xeomin"),
    (re.compile(r"\bBOTOX\b", re.IGNORECASE), "Botox"),
    (re.compile(r"\bKYBELLA\b", re.IGNORECASE), "Kybella"),
    (re.compile(r"\bRADIESSE\b", re.IGNORECASE), "Radiesse"),
    (re.compile(r"\bJeaveau\b", re.IGNORECASE), "Jeuveau"),
    (re.compile(r"\bundereye\b", re.IGNORECASE), "Under Eye"),
    (re.compile(r"\s*/\s*"), "/"),
    (re.compile(r"\s+-\s+"), " - "),
]

def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("’", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def exact_key(value: str) -> str:
    key = normalize_text(value).casefold()
    return key


def standardize_specific_name(value: str) -> str:
    text = normalize_text(value)
    if not text:
        return ""

    for pattern, replacement in TEXT_REPLACEMENTS:
        text = pattern.sub(replacement, text)

    text = normalize_text(text)

    mapped = EXACT_NAME_MAP.get(exact_key(text))
    if mapped:
        return mapped

    if text.islower():
        text = text.title()

    return text


def detect_nonservice(name: str) -> str:
    """名称是会员、促销标签、礼品卡、咨询或模特招募时返回该标签，是治疗、服务或产品时返回空串（决策模型判断）。"""
    kind = service_name_kinds([name])[0]
    return "" if kind == SERVICE else kind


def _matched_entities(normalized_name: str) -> List[MatchRule]:
    return [rule for rule in ENTITY_RULES if rule.pattern.search(normalized_name)]


def prefetch_alignments(names: Sequence[str]) -> None:
    """一批名称的对齐问题分两轮合成请求：先问名称是什么，再问未命中品牌词典的治疗名称属于肉毒素还是填充剂。"""
    normalized = list(dict.fromkeys(name for name in map(standardize_specific_name, names) if name))
    prefetch([service_name_kind_question(name) for name in normalized])
    prefetch([injectable_question(name) for name in normalized
              if not detect_nonservice(name) and not _matched_entities(name)])


def dedupe_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    ordered = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def infer_alignment(name: str, source_category: str | None = "") -> Dict[str, str]:
    source_category = source_category or ""
    normalized_name = standardize_specific_name(name)
    if not normalized_name:
        return {
            "aligned_service_name_normalized": "",
            "aligned_service_name_canonical": "",
            "aligned_service_category": "",
            "aligned_entity_list": "",
            "aligned_category_list": "",
            "alignment_confidence": "low",
            "needs_manual_review": "TRUE",
            "alignment_note": "Empty service_name",
        }

    nonservice = detect_nonservice(normalized_name)
    if nonservice:
        return {
            "aligned_service_name_normalized": normalized_name,
            "aligned_service_name_canonical": normalized_name,
            "aligned_service_category": f"nonservice_{nonservice}",
            "aligned_entity_list": normalized_name,
            "aligned_category_list": f"nonservice_{nonservice}",
            "alignment_confidence": "high",
            "needs_manual_review": "FALSE",
            "alignment_note": "Detected non-treatment commercial label",
        }

    rules = _matched_entities(normalized_name)
    matched_entities = dedupe_preserve_order([rule.entity for rule in rules])
    matched_categories = dedupe_preserve_order([rule.category for rule in rules])

    if not matched_entities:
        # 名称没有品牌词：按治疗部位或用途判断是肉毒素还是填充剂（决策模型）
        injectable = injectable_kinds([(normalized_name, None)])[0]
        if injectable == NEUROTOXIN:
            return {
                "aligned_service_name_normalized": normalized_name,
                "aligned_service_name_canonical": "Neurotoxin",
                "aligned_service_category": "neurotoxin",
                "aligned_entity_list": "Neurotoxin",
                "aligned_category_list": "neurotoxin",
                "alignment_confidence": "high",
                "needs_manual_review": "FALSE",
                "alignment_note": "Procedure judged a neurotoxin service",
            }
        if injectable == DERMAL_FILLER:
            return {
                "aligned_service_name_normalized": normalized_name,
                "aligned_service_name_canonical": "Dermal Filler",
                "aligned_service_category": "filler",
                "aligned_entity_list": "Dermal Filler",
                "aligned_category_list": "filler",
                "alignment_confidence": "medium",
                "needs_manual_review": "TRUE",
                "alignment_note": "Procedure judged a filler-style service",
            }
        if "neurotoxin" in source_category.casefold():
            return {
                "aligned_service_name_normalized": normalized_name,
                "aligned_service_name_canonical": "Neurotoxin",
                "aligned_service_category": "neurotoxin",
                "aligned_entity_list": "Neurotoxin",
                "aligned_category_list": "neurotoxin",
                "alignment_confidence": "medium",
                "needs_manual_review": "TRUE",
                "alignment_note": "Used source_category fallback for neurotoxin",
            }
        if "fillers & other injectables" in source_category.casefold():
            return {
                "aligned_service_name_normalized": normalized_name,
                "aligned_service_name_canonical": normalized_name,
                "aligned_service_category": "filler_or_other_injectable",
                "aligned_entity_list": normalized_name,
                "aligned_category_list": "filler_or_other_injectable",
                "alignment_confidence": "low",
                "needs_manual_review": "TRUE",
                "alignment_note": "Used source_category fallback for filler/injectable",
            }
        return {
            "aligned_service_name_normalized": normalized_name,
            "aligned_service_name_canonical": normalized_name,
            "aligned_service_category": "unknown",
            "aligned_entity_list": normalized_name,
            "aligned_category_list": "unknown",
            "alignment_confidence": "low",
            "needs_manual_review": "TRUE",
            "alignment_note": "No entity rule matched",
        }

    if len(matched_categories) == 1 and len(matched_entities) == 1:
        return {
            "aligned_service_name_normalized": normalized_name,
            "aligned_service_name_canonical": matched_entities[0],
            "aligned_service_category": matched_categories[0],
            "aligned_entity_list": matched_entities[0],
            "aligned_category_list": matched_categories[0],
            "alignment_confidence": "high",
            "needs_manual_review": "FALSE",
            "alignment_note": "Single clear entity match",
        }

    if len(matched_categories) == 1:
        return {
            "aligned_service_name_normalized": normalized_name,
            "aligned_service_name_canonical": "; ".join(matched_entities),
            "aligned_service_category": matched_categories[0],
            "aligned_entity_list": "|".join(matched_entities),
            "aligned_category_list": "|".join([matched_categories[0]] * len(matched_entities)),
            "alignment_confidence": "medium",
            "needs_manual_review": "TRUE",
            "alignment_note": "Multiple entities within one category",
        }

    return {
        "aligned_service_name_normalized": normalized_name,
        "aligned_service_name_canonical": "; ".join(matched_entities),
        "aligned_service_category": "mixed",
        "aligned_entity_list": "|".join(matched_entities),
        "aligned_category_list": "|".join(matched_categories),
        "alignment_confidence": "low",
        "needs_manual_review": "TRUE",
        "alignment_note": "Multiple categories matched",
    }

