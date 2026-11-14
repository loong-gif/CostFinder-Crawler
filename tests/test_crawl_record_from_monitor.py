from __future__ import annotations

from scripts.crawl_record_from_monitor import results_from_pages

CHECKED = "2026-11-15T06:01:00+00:00"


def page(status: str, change_at: str | None = None) -> dict:
    entry = {"status": status, "checked_at": CHECKED}
    if change_at:
        entry["last_change"] = {"check_id": "c", "monitor_id": "m", "finished_at": change_at}
    return entry


def test_results_use_the_latest_firecrawl_check_of_each_business_page() -> None:
    due = [
        {"business_id": 1, "urls": ["https://a.com/specials"], "last_crawled_at": "2026-11-01T00:00:00+00:00"},
        {"business_id": 2, "urls": ["https://b.com/x", "https://b.com/y"], "last_crawled_at": None},
        {"business_id": 3, "urls": ["https://c.com/z"], "last_crawled_at": "2026-11-01T00:00:00+00:00"},
        {"business_id": 4, "urls": ["https://d.com/never-checked"], "last_crawled_at": None},
        {"business_id": 5, "urls": ["https://e.com/old-change"], "last_crawled_at": "2026-11-10T00:00:00+00:00"},
    ]
    pages = {
        # 监控队列的页面沿用数据库写法，与到期商户的规范化地址按 normalize_source_url 对上
        "https://www.a.com/specials/": page("changed", "2026-11-14T06:01:00+00:00"),
        "https://b.com/x": page("error"),
        "https://b.com/y": page("same"),
        "https://c.com/z": page("error"),
        "https://e.com/old-change": page("same", "2026-11-05T06:01:00+00:00"),
    }
    assert results_from_pages(due, pages) == [
        {"business_id": 1, "ok": True, "changed": True},
        {"business_id": 2, "ok": True, "changed": False},
        {"business_id": 3, "ok": False, "changed": False},
        # 4 的页面还没被检查：不出结果，留到下次
        {"business_id": 5, "ok": True, "changed": False},
    ]
