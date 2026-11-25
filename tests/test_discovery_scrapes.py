from __future__ import annotations

from datetime import datetime, timedelta, timezone

from utils.discovery_scrapes import REUSE_MAX_AGE, reusable_scrape, save_scrape
from utils.firecrawl_scrape_raw_db import save_scrape_response
from utils.page_discovery_run import Firecrawl
from utils.raw_file_store import RawFileStore

URL = "https://clinic.example/specials"
DATA = {"markdown": "# Specials\nBotox $10/unit", "rawHtml": "<html>Botox $10/unit</html>",
        "metadata": {"title": "Specials"}}


def test_a_discovery_scrape_is_reused_within_half_the_evidence_window(tmp_path):
    captured = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
    save_scrape(tmp_path, URL, DATA, captured)
    assert reusable_scrape(tmp_path, URL, captured + REUSE_MAX_AGE) == (DATA, captured)
    # 超过证据时长一半（包括证据过期退回抓取阶段时）重新抓取
    assert reusable_scrape(tmp_path, URL, captured + REUSE_MAX_AGE + timedelta(seconds=1)) is None
    assert reusable_scrape(tmp_path, "https://clinic.example/other", captured) is None


class _Pages:
    """记录请求参数的单页抓取客户端。"""

    def __init__(self):
        self.calls = []

    def scrape(self, url, formats, *, only_main_content):
        self.calls.append((url, tuple(formats), only_main_content))
        return dict(DATA)


def test_discovery_requests_what_extraction_reads_and_keeps_it(tmp_path):
    fc = Firecrawl("http://firecrawl:3002", scrape_dir=tmp_path)
    fc.pages = _Pages()
    before = datetime.now(timezone.utc)
    page = fc.scrape(URL)
    assert page == {"markdown": DATA["markdown"], "rawHtml": DATA["rawHtml"]}
    assert fc.pages.calls == [(URL, ("markdown", "rawHtml"), True)]
    data, captured = reusable_scrape(tmp_path, URL, datetime.now(timezone.utc))
    assert data == DATA and captured >= before


def test_a_reused_scrape_keeps_its_capture_time_as_evidence_time(tmp_path):
    store = RawFileStore(tmp_path)
    captured = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
    row, = save_scrape_response(store, "fp1", URL, DATA, captured_at=captured)
    assert row["updated_at"] == captured.isoformat()
    fresh, = save_scrape_response(store, "fp2", URL + "?b", DATA)
    assert datetime.fromisoformat(fresh["updated_at"]) > captured
