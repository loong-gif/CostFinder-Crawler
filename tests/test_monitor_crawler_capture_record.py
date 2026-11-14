from __future__ import annotations

from crawler_monitor_support import QUOTE, artifact, local_firecrawl, monitor_once, page_html, without_ego_browser
from utils import state_docs
from utils.monitor_visibility_evidence import CRAWLER_SOURCE


def test_a_firecrawl_change_on_a_crawler_page_is_enqueued_once_per_check(tmp_path, css_site, monkeypatch):
    without_ego_browser(monkeypatch)
    url = css_site.add("specials", page_html(f"<p>{QUOTE}</p>"), content_type="text/html")
    firecrawl = local_firecrawl(css_site)
    report = monitor_once(tmp_path, firecrawl, url, check_id="check-1")
    assert artifact(tmp_path)["browser_fallback"] is False
    assert report["enqueued_urls"] == [url] and report["visibility"][0]["visibility_source"] == CRAWLER_SOURCE
    # 同一次检查再抓一次不重复入队；下一次检查判定的变化另行入队；没有判定变化的抓取只留证据
    monitor_once(tmp_path, firecrawl, url, check_id="check-1")
    monitor_once(tmp_path, firecrawl, url, check_id="check-2")
    monitor_once(tmp_path, firecrawl, url, check_id=None)
    events = [event for _, event in state_docs.items(tmp_path / "events")]
    assert sorted(event["firecrawl"]["check_id"] for event in events) == ["check-1", "check-2"]
    assert len(state_docs.items(tmp_path / "evidence")) == 4


def test_a_failed_scrape_is_reported_and_the_other_pages_are_captured(tmp_path, css_site, monkeypatch):
    without_ego_browser(monkeypatch)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep", lambda seconds: None)
    good = css_site.add("specials", page_html(f"<p>{QUOTE}</p>"), content_type="text/html")
    failing = css_site.add("firecrawl-fails", page_html(f"<p>{QUOTE}</p>"), content_type="text/html")
    report = monitor_once(tmp_path, local_firecrawl(css_site), good, failing)
    assert [row["url"] for row in report["page_errors"]] == [failing] and report["enqueued_urls"] == [good]


def test_crawler_evidence_keeps_the_final_address_and_title_after_a_redirect(tmp_path, css_site, monkeypatch):
    without_ego_browser(monkeypatch)
    url = css_site.add("specials", page_html(f"<p>{QUOTE}</p>"), content_type="text/html")
    old = css_site.add("old-specials", url, status=302, content_type="text/html")
    monitor_once(tmp_path, local_firecrawl(css_site), old)
    evidence = artifact(tmp_path)["rendered"]["browser"]
    assert (evidence["url"], evidence["final_url"], evidence["title"]) == (old, url, "Monthly Specials")


def test_a_non_2xx_crawl_is_not_crawler_evidence(tmp_path, css_site, monkeypatch):
    without_ego_browser(monkeypatch)
    url = css_site.add("specials", page_html(f"<p>{QUOTE}</p>"), status=300, content_type="text/html")
    report = monitor_once(tmp_path, local_firecrawl(css_site), url)
    assert report["visibility"][0]["crawler_reasons"] == ["crawl_status_not_ok"]
