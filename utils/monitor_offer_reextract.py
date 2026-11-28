# 抽取结构或文案导致的数据库/闸门报错：把报错原文送回模型再抽一次，然后重新规划。每种优惠身份最多一次。
from __future__ import annotations

from pathlib import Path

from utils import db_rejection
from utils.monitor_pending_sql import REJECTION_KIND, recorded_rejections
from utils.monitor_price_writer_plan import normalize_source_url
from utils.state_db import add_record, latest_record

MAX_REEXTRACT_ATTEMPTS = 1


def is_extraction_entry(entry: dict) -> bool:
    """已记录的拒绝是否还能把报错原文送回模型：必须有原文，且属于抽取结构/文案类。"""
    return bool(entry.get("error")) and db_rejection.is_extraction_guard(entry.get("guard"))


def _same_offer(first: dict, second: dict) -> bool:
    if first.get("business_id") != second.get("business_id"):
        return False
    first_id, second_id = first.get("offer_id"), second.get("offer_id")
    if first_id and second_id and first_id > 0 and second_id > 0:
        return first_id == second_id
    first_key, second_key = first.get("offer_key"), second.get("offer_key")
    return bool(first_key and second_key and first_key == second_key)


def offer_reextract_attempts(entries: list[dict], entry: dict) -> int:
    return sum(item.get("reextract_attempts", 0) for item in entries
               if is_extraction_entry(item) and _same_offer(item, entry))


def can_reextract(entries: list[dict], entry: dict) -> bool:
    if entry.get("scope") != "offer" or not is_extraction_entry(entry):
        return False
    return offer_reextract_attempts(entries, entry) < MAX_REEXTRACT_ATTEMPTS


def exclusions_for_plan(entries: list[dict]) -> list[dict]:
    """下一次规划应排除的条目：非抽取拒绝，以及已用尽重抽次数的抽取拒绝。file 范围本来就不按内容排除。"""
    return [entry for entry in entries if entry.get("scope") not in {None, "file"} and not can_reextract(entries, entry)]


def prior_errors_for_extract(entries: list[dict]) -> list[dict]:
    """仍可送回模型的抽取拒绝，带报错原文。"""
    return [entry for entry in entries if can_reextract(entries, entry)]


def mark_reextract_used(root: Path, url: str, used: list, identities: list[dict] | None = None) -> None:
    """把本次已送回模型的优惠身份记一次重抽。identities 为送回模型的拒绝记录身份
    （business_id、offer_key、offer_id），按商家与 offer 身份逐条对应；旧的调用只给 used（offer_key 或已有 offer_id）。"""
    if not used and not identities:
        return
    subject = normalize_source_url(url)
    entries = latest_record(root, REJECTION_KIND, subject)
    if not entries:
        return
    keys = set(used or [])
    changed = False
    for entry in entries:
        if not is_extraction_entry(entry):
            continue
        if identities is not None:
            hit = any(_same_offer(entry, identity) for identity in identities)
        else:
            offer_key, offer_id = entry.get("offer_key"), entry.get("offer_id")
            hit = bool((offer_key and offer_key in keys) or (offer_id and offer_id in keys))
        if hit:
            entry["reextract_attempts"] = entry.get("reextract_attempts", 0) + 1
            changed = True
    if changed:
        add_record(root, REJECTION_KIND, entries, subject=subject)


# 二次抽取里被采用的改正带上它所改正的拒绝记录身份（extract 写入 offer，计划读取），不写入数据库
CORRECTION_KEY = "reextract_correction"


def correction_identity(entry: dict) -> dict:
    return {"business_id": entry.get("business_id"), "offer_key": entry.get("offer_key"),
            "offer_id": entry.get("offer_id")}


def accepted_corrections(raw_offers: list, rejected: list[dict], business_id: int) -> dict[int, list[dict]]:
    """{offer 下标: 该 offer 作为已采用改正可以越过的拒绝记录}。只认本商家、抽取类且与改正所带身份为同一 offer 的
    记录；同一条记录对应到不止一个 offer（购买语义拆分、重复抽取）时不猜，哪个都不放行。"""
    claims: dict[int, set[int]] = {}
    for index, raw in enumerate(raw_offers):
        marker = raw.get(CORRECTION_KEY) if isinstance(raw, dict) else None
        if not isinstance(marker, dict):
            continue
        for identity in marker.get("identities") or []:
            if not isinstance(identity, dict) or identity.get("business_id") != business_id:
                continue
            for position, entry in enumerate(rejected):
                if entry.get("scope") == "offer" and is_extraction_entry(entry) and _same_offer(entry, identity):
                    claims.setdefault(position, set()).add(index)
    found: dict[int, list[dict]] = {}
    for position, indexes in sorted(claims.items()):
        if len(indexes) == 1:
            found.setdefault(next(iter(indexes)), []).append(rejected[position])
    return found


def correction_exemptions(raw_offers: list, rejected: list[dict],
                          business_id: int) -> tuple[dict[int, set[str]], dict[int, frozenset]]:
    """已采用改正在本轮规划中的放行范围：({offer 下标: 仍要排除的原文键}, {offer 下标: 可以写入的已有 offer id})。
    只去掉它改正的那几条记录；同一键或同一 id 还有别的拒绝记录时照样排除。"""
    keys: dict[int, set[str]] = {}
    ids: dict[int, frozenset] = {}
    for index, passed in accepted_corrections(raw_offers, rejected, business_id).items():
        remaining = [entry for entry in rejected if not any(entry is item for item in passed)]
        keys[index] = {entry["offer_key"] for entry in remaining if entry.get("offer_key")}
        still = {entry.get("offer_id") for entry in remaining if entry.get("offer_id")}
        ids[index] = frozenset(entry["offer_id"] for entry in passed
                               if entry.get("offer_id") and entry["offer_id"] > 0 and entry["offer_id"] not in still)
    return keys, ids


def recorded_plan_exclusions(root: Path, url: str) -> list[dict]:
    return exclusions_for_plan(recorded_rejections(root, url))


def recorded_prior_errors(root: Path, url: str) -> list[dict]:
    return prior_errors_for_extract(recorded_rejections(root, url))
