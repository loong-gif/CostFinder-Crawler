"""Single source for the discovery filter line used when promoting businesses.

review_count >= 50 matches the current catalogue (min 51); the score line of 4.0 was confirmed by
the user. Existing businesses below the score line (3 today, min 2.7) are only flagged.
"""
from __future__ import annotations

from typing import Any, Mapping

MIN_REVIEW_COUNT = 50
MIN_SCORE: float | None = 4.0  # confirmed by the user on 2026-10-15; below-line existing rows are flagged, never removed
REQUIRE_WEBSITE = True
# A below-line place must pass this many consecutive observations before promotion (anti-flap).
CONSECUTIVE_PASSES_TO_PROMOTE = 2

# Google Maps 类别是离散词表，这是明确不属于诊所的类别的精确词典（全部小写）；登记（passes_filter）与主题搜索共用
NON_CLINIC_CATEGORIES = frozenset({
    "physical fitness program", "gym", "yoga studio", "pilates studio", "hair salon", "barber shop", "nail salon",
    "corporate office", "software company", "marketing agency", "internet marketing service", "pharmacy",
    "federal government office", "government office", "hospital", "medical center", "dentist", "dental clinic",
    "cosmetic dentist",
    "massage supply store", "medical equipment manufacturer", "beauty products wholesaler", "hairdresser",
    "eyelash salon", "factory equipment supplier", "mental health clinic", "psychotherapist",
    "addiction treatment center", "eating disorder treatment center",
})


def is_non_clinic_category(category: Any) -> bool:
    """类别字符串可能用 ', ' 列出多个类别（例如 'Hair salon, Beauty salon'），按第一个（主要）类别判定。"""
    primary = str(category or "").split(",")[0].strip().casefold()
    return primary in NON_CLINIC_CATEGORIES


def passes_filter(candidate: Mapping[str, Any], min_review_count: int = MIN_REVIEW_COUNT) -> bool:
    """Return True when a discovered place is on or above the filter line.

    Topic-search batches pass min_review_count=0: a clinic whose site the search found is kept whatever its review count.
    """
    if is_non_clinic_category(candidate.get("category")):
        return False
    review_count = candidate.get("review_count")
    if min_review_count and (review_count is None or int(review_count) < min_review_count):
        return False
    score = candidate.get("score")
    if MIN_SCORE is not None and (score is None or float(score) < MIN_SCORE):
        return False
    if REQUIRE_WEBSITE and not str(candidate.get("website") or "").strip():
        return False
    return True
