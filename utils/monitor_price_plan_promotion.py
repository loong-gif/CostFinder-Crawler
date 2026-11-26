# 组装一个 promotion 的写入值：内容清洗、与数据库同口径的促销检查、数据库拒过的促销处理。
from __future__ import annotations

from utils.db_write_repair import repaired_content
from utils.monitor_price_plan_common import _Review
from utils.monitor_price_plan_identity import _promotion_content
from utils.promotion_rules import PromotionRejected, check_promotion

# 数据库只在这些列变化时检查已有行（fn_guard_clinic_promotion）
_CHECKED_COLUMNS = ("source_url", "promotion_title", "promotion_content", "is_active", "campaign_end_date")
# 决定促销身份的列：已有的 hub 子页面行保持原值
_IDENTITY_COLUMNS = ("source_url", "promotion_title", "promotion_content")


def promotion_values(existing: dict | None, campaign: dict, *, business_id: int, url: str, quotes: list[str],
                     complete: bool, hold_parent: bool, database_rejected: bool, notes: list) -> dict:
    """返回要写入的列；新行或无法写入的已有行不合规则时抛出 _Review。"""
    if database_rejected:
        if existing is None:
            raise _Review("database_rejected")
        values = {"is_active": True}
    elif hold_parent and existing is not None:
        values = {"is_active": True}
    else:
        values = {"business_id": business_id,
                  "source_url": existing["source_url"] if existing else url,
                  "is_active": True,
                  "promotion_content": _promotion_content(existing, quotes, complete),
                  **{k: v for k, v in campaign.items() if v is not None or k != "promotion_title"}}
    if existing is None:
        if not values.get("promotion_title"):
            raise _Review("page_title_unavailable")
        values.setdefault("campaign_start_date", None)
        values.setdefault("campaign_end_date", None)
    if "promotion_content" in values:
        content = repaired_content(values["promotion_content"])
        if content:
            values["promotion_content"] = content
        elif existing is None:
            raise _Review("empty_promotion_content")
        else:
            del values["promotion_content"]
    if existing is not None and all(existing.get(k) == values[k] for k in _CHECKED_COLUMNS if k in values):
        return values
    merged = {**(existing or {}), **values}
    try:
        # 过期活动已按页面观察日期在 collect_expected_offers 排除；规划不读时钟，这里不传结束日期
        check_promotion(merged["source_url"], merged.get("promotion_title"), merged.get("promotion_content") or [],
                        is_active=merged.get("is_active") is True, campaign_end_date=None)
    except PromotionRejected as exc:
        if existing is None or exc.code != "hub_child_url":
            raise _Review(exc.code) from None
        notes.append({"reason": exc.code, "promotion_ids": [existing["promotion_id"]], "blocking": False})
        return {k: v for k, v in values.items() if k not in _IDENTITY_COLUMNS}
    return values
