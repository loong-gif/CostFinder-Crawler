from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from scripts.firecrawl_self_hosted_monitor import response_markdown, run_monitor
from utils import state_docs


def test_response_markdown_supports_v1_envelope() -> None:
    assert response_markdown({"success": True, "data": {"markdown": "price $12"}}) == "price $12"


CLOUDFLARE_BLOCK = "Please enable cookies.\n\nSorry, you have been blocked\n============================\n"


class _Response:
    def __init__(self, status_code: int, payload: dict):
        self.status_code, self.payload, self.ok = status_code, payload, status_code < 400
        self.text = json.dumps(payload)

    def json(self):
        return self.payload


def _monitor(monkeypatch, response: _Response, rendered: list[str], *, ego_error: str | None = None):
    from scripts.firecrawl_self_hosted_monitor import SelfHostedMonitor
    from utils.ego_browser import BrowserScrapeFailed

    captured = {}

    def post(url, **kwargs):
        captured.update(kwargs)
        return response

    def ego(url):
        rendered.append(url)
        if ego_error:
            raise BrowserScrapeFailed(ego_error)
        return {"markdown": "# Promotions\n\nBotox $10 per unit", "metadata": {"engine": "ego"}}

    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.requests.post", post)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.ego_scrape", ego)
    return SelfHostedMonitor("http://local", "", 1, Path(tempfile.mkdtemp())), captured


def test_monitor_scrapes_with_fast_mode_only(monkeypatch) -> None:
    rendered: list[str] = []
    monitor, captured = _monitor(monkeypatch, _Response(200, {"success": True, "data": {
        "markdown": "price $12", "metadata": {"statusCode": 200}}}), rendered)
    assert response_markdown(monitor.scrape_document("https://example.com")) == "price $12"
    assert captured["json"] == {"url": "https://example.com", "formats": ["markdown", "rawHtml"], "onlyMainContent": True,
                                "excludeTags": ["nav", "footer", "script", "style", "noscript"], "fastMode": True}
    assert rendered == []


def test_monitor_renders_with_ego_when_fast_mode_has_no_content(monkeypatch) -> None:
    cases = [
        _Response(408, {"success": False, "code": "SCRAPE_TIMEOUT"}),
        _Response(200, {"success": True, "data": {"markdown": CLOUDFLARE_BLOCK, "metadata": {"statusCode": 403}}}),
        _Response(200, {"success": True, "data": {"markdown": "  ", "metadata": {"statusCode": 200}}}),
        # Firecrawl 自身出错时，响应里残留的 data 不是页面正文
        _Response(500, {"success": False, "data": {"markdown": "Botox $12 per unit", "metadata": {"statusCode": 200}}}),
    ]
    for response in cases:
        rendered: list[str] = []
        monitor, _ = _monitor(monkeypatch, response, rendered)
        payload = monitor.scrape_document("https://www.laseraway.com/promotions/")
        assert payload["success"] is True and payload["data"]["metadata"]["engine"] == "ego"
        assert response_markdown(payload) == "# Promotions\n\nBotox $10 per unit"
        assert rendered == ["https://www.laseraway.com/promotions/"]


def test_monitor_keeps_a_404_as_the_page_result_without_rendering(monkeypatch) -> None:
    rendered: list[str] = []
    gone = {"success": True, "data": {"markdown": "# Page not found", "metadata": {"statusCode": 404}}}
    monitor, _ = _monitor(monkeypatch, _Response(200, gone), rendered)
    assert monitor.scrape_document("https://clinic.example/old-specials") == gone
    assert rendered == []


def test_monitor_records_both_engines_when_ego_also_fails(monkeypatch) -> None:
    from scripts.firecrawl_self_hosted_monitor import ScrapeFailure

    rendered: list[str] = []
    monitor, _ = _monitor(monkeypatch, _Response(408, {"success": False, "code": "SCRAPE_TIMEOUT"}), rendered,
                          ego_error="ego_timeout")
    with pytest.raises(ScrapeFailure, match="ego_scrape_failed") as failure:
        monitor.scrape_document("https://slow.example/specials")
    assert failure.value.raw_response == {
        "fast_mode": {"http_status": 408, "body": {"success": False, "code": "SCRAPE_TIMEOUT"}}, "ego_error": "ego_timeout"}


def test_capture_saves_evidence_for_every_page_and_queues_only_firecrawl_changes(tmp_path: Path, monkeypatch) -> None:
    from scripts.firecrawl_self_hosted_monitor import ScrapeFailure

    class FakeMonitor:
        def __init__(self, *args, **kwargs):
            pass

        def scrape_document(self, url: str) -> dict:
            if "down" in url:
                raise ScrapeFailure("ego_scrape_failed", {"ego_error": "timeout"})
            return {"success": True, "data": {"markdown": f"Botox special: $12/unit at {url}"}}

    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor", FakeMonitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep", lambda _: None)
    urls = ["https://a.test/specials", "https://b.test/specials", "https://down.test/specials"]
    config = {"monitors": {"daily_01": {"targets": [{"urls": urls}]}}}
    change = {"change_type": "firecrawl_changed", "check_id": "c1", "reason": "Botox price dropped"}
    report = run_monitor(config, "daily_01", api_url="http://local", api_key="", state_dir=tmp_path, timeout=1,
                         limit=None, workers=1, changes={"https://a.test/specials": change,
                                                         "https://down.test/specials": change})
    assert report["captured"] == 2 and report["error"] == 1 and report["enqueued_urls"] == ["https://a.test/specials"]
    assert sorted(body["url"] for _, body in state_docs.items(tmp_path / "evidence")) == urls[:2]
    [(_, event)] = state_docs.items(tmp_path / "events")
    assert event["url"] == "https://a.test/specials" and event["change_type"] == "firecrawl_changed"
    assert event["firecrawl"]["reason"] == "Botox price dropped" and event["status"] == "pending"
    # 抓取失败的页面只留失败证据，不入队；变化页面留在待抓取清单里由下一轮处理
    [(_, failure)] = state_docs.items(tmp_path / "failed_evidence")
    assert failure["url"] == "https://down.test/specials"
    # 同一次 Firecrawl 判定再抓一次也不重复入队
    run_monitor(config, "daily_01", api_url="http://local", api_key="", state_dir=tmp_path, timeout=1, limit=None,
                workers=1, changes={"https://a.test/specials": change}, urls_filter={"https://a.test/specials"})
    assert len(state_docs.items(tmp_path / "events")) == 1
