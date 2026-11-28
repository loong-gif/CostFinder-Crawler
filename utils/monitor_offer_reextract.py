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


def mark_reextract_used(root: Path, url: str, used: list) -> None:
    """把本次已送回模型的优惠身份记一次重抽。used 为 offer_key 或已有 offer_id。"""
    if not used:
        return
    subject = normalize_source_url(url)
    entries = latest_record(root, REJECTION_KIND, subject)
    if not entries:
        return
    keys = set(used)
    changed = False
    for entry in entries:
        if not is_extraction_entry(entry):
            continue
        offer_key, offer_id = entry.get("offer_key"), entry.get("offer_id")
        if (offer_key and offer_key in keys) or (offer_id and offer_id in keys):
            entry["reextract_attempts"] = entry.get("reextract_attempts", 0) + 1
            changed = True
    if changed:
        add_record(root, REJECTION_KIND, entries, subject=subject)


def recorded_plan_exclusions(root: Path, url: str) -> list[dict]:
    return exclusions_for_plan(recorded_rejections(root, url))


def recorded_prior_errors(root: Path, url: str) -> list[dict]:
    return prior_errors_for_extract(recorded_rejections(root, url))
