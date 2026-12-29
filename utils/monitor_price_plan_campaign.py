from __future__ import annotations

from calendar import monthrange
from datetime import date
import re
from typing import Any

from utils.monitor_price_plan_common import _Review, _text
from utils.page_title import TitleUnavailable, choose_title
from utils.promo_extraction import _consensus_date
from utils.promotion_rules import today, yearless_date


def _date(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _Review("invalid_campaign_date")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise _Review("invalid_campaign_date") from None


def _on_page(value: date, text: str, yearless: bool) -> bool:
    month = rf"(?:{value.month}|{value.month:02d})"
    day = rf"(?:{value.day}|{value.day:02d})"
    month_name = value.strftime("%B")
    short = "Sept?" if value.month == 9 else month_name[:3]
    named = rf"(?:{month_name}|{short}\.?)"
    span = rf"{named}\s*\d{{1,2}}(?:st|nd|rd|th)?\s*(?:[-–—]|to|through)\s*{day}(?:st|nd|rd|th)?"
    if yearless:
        patterns = [rf"{named}\s*{day}(?:st|nd|rd|th)?", rf"{day}(?:st|nd|rd|th)?\s+{named}", rf"{month}/{day}(?!/\d)", span]
        if value.day == monthrange(value.year, value.month)[1]:
            patterns.append(rf"{named}(?!\.?\s*\d)")
        patterns = [rf"{p}(?!\s*[,/-]?\s*\d{{4}}\b)" for p in patterns]
    else:
        patterns = [re.escape(value.isoformat()), rf"{month}[-/]{day}[-/]{value.year}",
                    rf"{span}(?:\s*,\s*|\s+){value.year}",
                    rf"{named}\s*{day}(?:st|nd|rd|th)?\s*(?:[-–—]|to|through)\s*\d{{1,2}}(?:st|nd|rd|th)?(?:\s*,\s*|\s+){value.year}",
                    rf"{named},?\s*{day}(?:st|nd|rd|th)?(?:\s*,\s*|\s+){value.year}",
                    rf"{day}(?:st|nd|rd|th)?\s+{named}\s*,?\s+{value.year}"]
        if 2000 <= value.year <= 2099:
            patterns.append(rf"{month}[-/]{day}[-/]{value.year % 100:02d}")
    return any(re.search(rf"(?<!\w){pattern}(?!\w)", text, re.I) for pattern in patterns)


def page_title(evidence: dict) -> str | None:
    """promotion_title 只取渲染页面的 <title>（AGENTS.md 第 3 节）；首页、错误页、拦截页一类的通用标题不能代表页面。"""
    try:
        return choose_title([str(evidence.get("page_title") or "")])
    except TitleUnavailable:
        return None


def _campaign(offer: dict, evidence: dict) -> dict:
    fields = {
        "promotion_title": page_title(evidence),
        "campaign_start_date": offer.get("campaign_start_date", evidence.get("promotion_start_date", evidence.get("campaign_start_date"))),
        "campaign_end_date": offer.get("campaign_end_date", evidence.get("promotion_end_date", evidence.get("campaign_end_date"))),
    }
    observed = evidence.get("observed_date")
    year = date.fromisoformat(observed).year if isinstance(observed, str) and observed else today().year
    text = str(evidence.get("date_text", evidence.get("markdown")) or "")
    if "date_evidence" in offer:
        quote = offer["date_evidence"]
        if quote and " ".join(quote.split()) not in " ".join(text.split()):
            raise _Review("unsupported_campaign_evidence")
        text = quote or ""
    for key in ("campaign_start_date", "campaign_end_date"):
        raw = fields[key]
        yearless = isinstance(raw, str) and not re.search(r"\d{4}", raw)
        if yearless:
            short = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2})", raw.strip())
            if short:
                try:
                    parsed = date(2000 + int(short[3]), int(short[1]), int(short[2]))
                except ValueError:
                    parsed = None
            else:
                parsed = yearless_date(raw, year)
            yearless = not short
        else:
            try:
                parsed = date.fromisoformat(_date(raw)) if raw else None
            except _Review:
                # 读不出的日期存 NULL，不阻断更新
                parsed = None
        # 页面上写的是没有年份的日期时，按观察当年对应
        page_yearless = parsed is not None and not yearless and parsed.year == year and not _on_page(parsed, text, False)
        fields[key] = (parsed.isoformat() if parsed and (_on_page(parsed, text, yearless)
                                                        or page_yearless and _on_page(parsed, text, True)) else None)
        if parsed and "date_evidence" in offer and not fields[key]:
            raise _Review("unsupported_campaign_date")
    if fields["campaign_start_date"] and fields["campaign_end_date"] and fields["campaign_start_date"] > fields["campaign_end_date"]:
        # 起止颠倒的日期无法判断哪一个错了，都存 NULL
        fields["campaign_start_date"] = fields["campaign_end_date"] = None
    return fields


def _campaign_key(row: dict) -> tuple:
    return (_text(row.get("promotion_title")), row.get("campaign_start_date"), row.get("campaign_end_date"))


def matching_active_campaigns(promotions: list[dict], campaign: dict) -> list[dict]:
    title = _text(campaign.get("promotion_title"))
    return [p for p in promotions if p.get("is_active") is True
            and p.get("campaign_end_date") == campaign["campaign_end_date"]
            and (not title or _text(p.get("promotion_title")) == title)]


def shared_campaign_dates(campaigns: list[dict], complete: bool) -> None:
    # 同一来源只有一行促销。部分抓取保留已有日期，完整抓取只写各优惠共有的日期。
    for field in ("campaign_start_date", "campaign_end_date"):
        shared = _consensus_date(campaigns, field) if complete else None
        for campaign in campaigns:
            if complete:
                campaign[field] = shared
            else:
                campaign.pop(field, None)
