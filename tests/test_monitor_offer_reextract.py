"""抽取结构/文案导致的数据库报错：记录原文、送回重抽、用尽次数后排除；时机类拒绝不重抽。"""
from __future__ import annotations

from utils.monitor_offer_reextract import (
    MAX_REEXTRACT_ATTEMPTS, can_reextract, exclusions_for_plan, mark_reextract_used,
    prior_errors_for_extract,
)
from utils.monitor_price_writer_plan import normalize_source_url
from utils.state_db import add_record
from utils.monitor_pending_sql import REJECTION_KIND

URL = "https://clinic.example/specials"
ERROR = (
    "Failed to run sql query: ERROR:  23514: item_rejected:too_long: offer 10 item "
    + ("Xeomin holiday package complimentary units " * 4)
)


def _entry(**changes):
    value = {"deployed_at": "2026-11-28T00:00:00+00:00", "business_id": 7, "sql_sha256": "abc",
             "guard": "item_rejected:too_long", "scope": "offer", "offer_key": "buy 100 units of xeomin get 40 free",
             "offer_id": None, "error": ERROR, "reextract_attempts": 0}
    return {**value, **changes}


def test_extraction_error_is_retried_once_then_excluded():
    entries = [_entry()]
    assert prior_errors_for_extract(entries) == entries
    assert exclusions_for_plan(entries) == []
    entries[0]["reextract_attempts"] = MAX_REEXTRACT_ATTEMPTS
    assert prior_errors_for_extract(entries) == []
    assert exclusions_for_plan(entries) == entries


def test_evidence_expired_and_review_rejected_are_not_reextracted():
    expired = _entry(guard="evidence_expired", error="P0001: evidence_expired: captured 2026-11-24T00:00:00+00:00",
                     sql_sha256="exp")
    stale = _entry(guard="stale_plan", error="P0001: stale_plan: promotion 7", sql_sha256="stale")
    review = _entry(guard="review_rejected", error="review_rejected: expired spring page", sql_sha256="rev")
    campaign = _entry(guard="promotion_rejected:expired_campaign",
                      error="promotion_rejected:expired_campaign: ended 2026-03-01", scope="promotion")
    # 没有报错原文的旧条目也不重抽
    legacy = _entry(error=None)
    legacy.pop("error")
    legacy.pop("reextract_attempts")
    entries = [expired, stale, review, campaign, legacy]
    assert prior_errors_for_extract(entries) == []
    assert all(not can_reextract(entries, entry) for entry in entries)
    # 不能重抽的条目（含过期证据若被误记）规划时排除；file 范围除外
    assert exclusions_for_plan(entries) == entries


def test_mark_reextract_used_increments_only_the_matching_offer(tmp_path):
    first, second = _entry(), _entry(offer_key="other offer", sql_sha256="def", guard="batch_gate_failed",
                                     error="P0001: batch_gate_failed: {}")
    add_record(tmp_path, REJECTION_KIND, [first, second], subject=normalize_source_url(URL))
    mark_reextract_used(tmp_path, URL, [first["offer_key"]])
    from utils.state_db import latest_record
    entries = latest_record(tmp_path, REJECTION_KIND, normalize_source_url(URL))
    by_key = {entry["offer_key"]: entry["reextract_attempts"] for entry in entries}
    assert by_key[first["offer_key"]] == 1 and by_key[second["offer_key"]] == 0


def test_mark_reextract_used_with_identities_counts_only_that_branch(tmp_path):
    from utils.monitor_offer_reextract import correction_identity
    from utils.state_db import latest_record
    own, branch = _entry(), _entry(business_id=8, sql_sha256="def")
    add_record(tmp_path, REJECTION_KIND, [own, branch], subject=normalize_source_url(URL))
    mark_reextract_used(tmp_path, URL, [own["offer_key"]], [correction_identity(own)])
    entries = latest_record(tmp_path, REJECTION_KIND, normalize_source_url(URL))
    by_business = {entry["business_id"]: entry["reextract_attempts"] for entry in entries}
    assert by_business == {7: 1, 8: 0}
    # 用过的记录此后照常排除：这一轮由 build_plan 只放行带改正身份的那一条
    assert exclusions_for_plan(entries) == [entry for entry in entries if entry["business_id"] == 7]
