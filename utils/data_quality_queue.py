"""数据质量审核结果的下游读取：复查队列中要重新抽取的来源，审核报告中要重新关联服务的 offer item。"""
from __future__ import annotations

# offer 组成问题：按当前来源内容重新抽取即修正，来源 id 由 extract-offers 自动选入（reextract_sources）
REEXTRACT_RULES = frozenset({"independent_options", "unsupported_quantity", "H_member_nonmember_regular",
                             "F_from_price_dropped", "blanket_scope_components", "missing_items",
                             "G_units_in_text_not_delivered"})


def reextract_sources(queue: dict) -> dict[str, list[int]]:
    """复查队列中带重新抽取类原因、尚未解决的来源 id：{promotions, memberships}。"""
    entries = [e for e in queue.get("entries", []) if e.get("status") != "resolved"
               and REEXTRACT_RULES & set(e.get("reasons", []))]
    return {"promotions": sorted({i for e in entries for i in e.get("promotion_ids", [])}),
            "memberships": sorted({i for e in entries for i in e.get("membership_ids", [])})}


def relink_items(report: dict) -> list[int]:
    """quality 报告中交给 link-services 重新判定服务映射的 offer_item_id。"""
    return sorted({i["id"] for i in report.get("issues", []) if i.get("status") == "relink"})
