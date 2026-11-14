"""Value review of discovered promotion / membership pages and the add-to-monitor decision.

The review never writes anything: it scores a page that already passed the price-evidence gate and
returns ``add``, ``add_with_review`` or ``skip`` with reasons. Adding a URL to the monitor only starts
baseline capture; the monitor's own visibility and review gates still decide what reaches the database.
Whether a page is for another city's branch, an educational cost article or a blog post, and whether its
evidence names a service, is answered by the decision model (utils/page_decisions.py).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlparse

from config.discovery_filters import passes_filter
from utils.page_decisions import (
    ARTICLE, MEMBERSHIP, answers, cost_article_question, is_cost_article, name_priced_items, other_branch_pages,
    other_branch_question, priced_item_question, url_kind, url_kind_question)
from utils.promo_page_discovery import is_aggregator

ADD_THRESHOLD = 65
REVIEW_THRESHOLD = 45
MAX_PAGES_PER_BUSINESS = 6


@dataclass(frozen=True)
class BusinessContext:
    business_id: int
    name: str
    city: str
    review_count: Optional[int]
    score: Optional[float]
    website: str
    has_active_offer: bool  # active promotion or any membership already stored
    never_processed: bool   # nothing stored at all: promotions, services, offers, memberships


def _branch_entry(record: Mapping[str, Any], city: str) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    return ({"url": record.get("url"), "title": record.get("title")},
            {"name": record.get("business") or "", "city": city})


def different_page_cities(records: Sequence[Mapping[str, Any]]) -> List[bool]:
    """每条决策记录（url、title、business、city）的页面是不是另一个城市的分店页面；没有城市时不判定。"""
    asked = [index for index, record in enumerate(records) if record.get("city")]
    answers_ = other_branch_pages([_branch_entry(records[index], str(records[index]["city"])) for index in asked])
    found = [False] * len(records)
    for index, other in zip(asked, answers_):
        found[index] = other
    return found


def different_page_city(page: Mapping[str, Any], city: str) -> bool:
    return bool(city) and other_branch_pages([_branch_entry(page, city)])[0]


def prefetch_review(pages: Sequence[Mapping[str, Any]], businesses: Mapping[int, BusinessContext]) -> None:
    """全部页面的决策问题合成一次请求（分组并行），之后逐页评审时读缓存。"""
    questions = []
    for page in pages:
        business = businesses.get(int(page["business_id"]))
        if business is None:
            continue
        evidence = [str(e) for e in page.get("evidence") or []]
        if business.city:
            questions.append(other_branch_question(*_branch_entry({**page, "business": business.name}, business.city)))
        if page.get("url"):
            questions += [url_kind_question(page["url"]), cost_article_question(page["url"], evidence)]
        questions += [priced_item_question(e) for e in evidence]
    answers(questions)


def review_page(page: Mapping[str, Any], business: BusinessContext, today: Optional[dt.date] = None) -> Dict[str, Any]:
    today = today or dt.date.today()
    url = str(page.get("url") or "")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    reasons: List[str] = []
    status = page.get("status")

    def skip(reason: str, score: int = 0) -> Dict[str, Any]:
        return {"decision": "skip", "score": score, "reasons": [reason]}

    if different_page_city({**page, "business": business.name}, business.city):
        return skip("different_page_city")
    if status not in ("valid", "needs_review"):
        return skip(f"status_{status}")
    if is_aggregator(host.removeprefix("www.")):
        return skip("aggregator_or_directory")
    if (parsed.path or "/") == "/":
        return skip("homepage")
    evidence = [str(e) for e in page.get("evidence") or []]
    if not evidence:
        return skip("no_evidence")
    end_dates = [d for d in page.get("end_dates") or [] if d]
    if end_dates and max(end_dates) < today.isoformat():
        return skip(f"expired_{max(end_dates)}")

    # 讲某项治疗一般要花多少钱的科普文章引用的是市场价格区间，不是本店的价格或优惠
    if page.get("kind") != MEMBERSHIP and is_cost_article(url, evidence):
        return skip("informational_article")

    score = 40 if status == "valid" else 25
    reasons.append(f"status_{status}")
    lines = min(len(evidence), 3)
    score += 8 * lines
    reasons.append(f"{len(evidence)}_evidence_lines")
    if any("$" in e for e in evidence):
        score += 8
        reasons.append("states_amounts")
    if any(name_priced_items(evidence)):
        score += 8
        reasons.append("names_a_service")
    kind = page.get("kind") or page.get("kind_hint") or ""
    if kind in ("promotion", "membership"):
        score += 8
    elif kind == "pricing":
        score += 4
    sources = page.get("sources") or []
    if len(set(sources)) >= 2:
        score += 5
        reasons.append("found_by_" + "+".join(sorted(set(sources))))
    if end_dates:
        soonest = min(d for d in end_dates if d >= today.isoformat())
        if (dt.date.fromisoformat(soonest) - today).days <= 90:
            score += 4
            reasons.append(f"ends_{soonest}")
    if passes_filter({"review_count": business.review_count, "score": business.score, "website": business.website}):
        score += 8
    else:
        score -= 10
        reasons.append("business_below_filter_line")
    if business.never_processed:
        score += 12
        reasons.append("business_never_processed")
    elif not business.has_active_offer:
        score += 8
        reasons.append("business_has_no_active_offer")
    if url_kind(url) == ARTICLE:
        score -= 15
        reasons.append("blog_post")
    score = max(0, min(100, score))

    if status == "valid" and score >= ADD_THRESHOLD:
        decision = "add"
    elif score >= REVIEW_THRESHOLD:
        decision = "add_with_review"
        if status == "needs_review":
            reasons.append("visibility_needs_review")
    else:
        decision = "skip"
        reasons.append("low_value")
    return {"decision": decision, "score": score, "reasons": reasons}


def decide(pages: List[Dict[str, Any]], businesses: Mapping[int, BusinessContext],
           today: Optional[dt.date] = None) -> List[Dict[str, Any]]:
    """Review every page, drop duplicates by (URL, business) and cap how many pages one business adds.

    连锁品牌的多家分店共用同一个页面时，每家分店各保留一条决策。
    """
    out: Dict[tuple, Dict[str, Any]] = {}
    prefetch_review(pages, businesses)
    for page in pages:
        biz = businesses.get(int(page["business_id"]))
        if biz is None:
            continue
        verdict = review_page(page, biz, today)
        record = {
            "url": page["url"], "business_id": biz.business_id, "business": biz.name, "city": biz.city,
            "kind": page.get("kind") or page.get("kind_hint"), "status": page.get("status"),
            "sources": page.get("sources") or [], "title": page.get("title") or "",
            "end_dates": page.get("end_dates") or [], "evidence": (page.get("evidence") or [])[:3], **verdict,
        }
        key = (page["url"], biz.business_id)
        previous = out.get(key)
        # 重试抓到的结果（哪怕被排除）取代同分的抓取失败记录，跳过原因才如实
        if (previous is None or record["score"] > previous["score"]
                or (record["score"] == previous["score"] and previous["status"] == "scrape_failed"
                    and record["status"] != "scrape_failed")):
            out[key] = record
    records = sorted(out.values(), key=lambda r: (-r["score"], r["url"]))
    per_business: Dict[int, int] = {}
    seen_evidence: Dict[int, set] = {}
    for record in records:
        if record["decision"] == "skip":
            continue
        # A page whose evidence is already carried by a better page of the same business adds nothing
        # (boilerplate such as "$50 off your first visit" repeated across SEO landing pages).
        lines = {" ".join(e.casefold().split()) for e in record["evidence"]}
        covered = seen_evidence.setdefault(record["business_id"], set())
        if lines and lines <= covered:
            record["decision"] = "skip"
            record["reasons"].append("duplicate_evidence")
            continue
        covered |= lines
        count = per_business.get(record["business_id"], 0)
        if count >= MAX_PAGES_PER_BUSINESS:
            record["decision"] = "skip"
            record["reasons"].append("business_page_cap")
        else:
            per_business[record["business_id"]] = count + 1
    return records
