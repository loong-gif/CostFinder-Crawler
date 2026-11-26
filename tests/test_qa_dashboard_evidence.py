from __future__ import annotations

from datetime import datetime, timezone

from markupsafe import Markup
from PIL import Image

from scripts.run_data_quality_audit import load_captures
from utils.monitor_price_store import atomic_json
from utils.qa_dashboard_evidence import EvidenceIndex, highlight, is_stale

URL = "https://spa.test/specials"


def write_capture(directory, captured_at, markdown, *, url=URL, screenshot="both"):
    """监控 render_page 写出的目录结构：browser.json、desktop/screenshot.png，evidence.json 存入 costfinder.db。

    screenshot 指定 browser.json 在哪里记录截图路径：both、top（只在顶层）、coverage（只在桌面覆盖记录）。
    """
    shot = directory / "desktop" / "screenshot.png"
    shot.parent.mkdir(parents=True)
    Image.new("RGB", (4, 4), "white").save(shot)
    desktop = {"width": 1440, "complete": True, "accessible": True, "captured_at": captured_at}
    browser = {"url": url, "captured_at": captured_at, "accessible": True, "complete": True,
               "image_review_required": False, "text": markdown, "breakpoint_coverage": {"desktop": desktop}}
    if screenshot in ("both", "top"):
        browser["screenshot_path"] = str(shot)
    if screenshot in ("both", "coverage"):
        desktop["screenshot_path"] = str(shot)
    atomic_json(directory / "browser.json", browser)
    atomic_json(directory / "evidence.json", {"url": url, "markdown": markdown})
    return shot


def offer(raw, **changes):
    value = {"offer_raw_text": raw, "regular_price": None, "discount_price": None, "discount_amount": None,
             "discount_percent": None, "items": []}
    return {**value, **changes}


def found(result):
    return {row["value"]: row["found"] for row in result["amounts"]}


def test_latest_returns_the_newest_capture_across_both_capture_roots(tmp_path):
    write_capture(tmp_path / "sync" / "old", "2026-10-01T00:00:00+00:00", "old page")
    shot = write_capture(tmp_path / "data_quality" / "captures" / "new", "2026-10-03T00:00:00+00:00", "new page")
    write_capture(tmp_path / "sync" / "middle", "2026-10-02T00:00:00+00:00", "middle page")
    capture = EvidenceIndex(tmp_path).latest(URL)
    assert capture == {"url": URL, "captured_at": "2026-10-03T00:00:00+00:00", "screenshot_path": shot,
                       "text": "new page", "directory": tmp_path / "data_quality" / "captures" / "new"}


def test_latest_matches_urls_after_normalisation(tmp_path):
    write_capture(tmp_path / "sync" / "e1", "2026-10-01T00:00:00+00:00", "page")
    index = EvidenceIndex(tmp_path)
    assert index.latest("http://www.SPA.test/specials/")["url"] == URL
    assert index.latest(URL + "?page=2") is None
    assert index.latest("https://spa.test/other") is None


def test_screenshot_path_comes_from_either_record_and_requires_the_file(tmp_path):
    top = write_capture(tmp_path / "sync" / "top", "2026-10-01T00:00:00+00:00", "a",
                        url="https://spa.test/top", screenshot="top")
    covered = write_capture(tmp_path / "sync" / "covered", "2026-10-01T00:00:00+00:00", "b",
                            url="https://spa.test/covered", screenshot="coverage")
    write_capture(tmp_path / "sync" / "gone", "2026-10-01T00:00:00+00:00", "c",
                  url="https://spa.test/gone").unlink()
    captures = load_captures(tmp_path)
    assert captures["https://spa.test/top"]["screenshot_path"] == str(top)
    assert captures["https://spa.test/top"]["directory"] == str(tmp_path / "sync" / "top")
    assert captures["https://spa.test/covered"]["screenshot_path"] == str(covered)
    assert captures["https://spa.test/gone"]["screenshot_path"] is None
    assert EvidenceIndex(tmp_path).latest("https://spa.test/gone")["screenshot_path"] is None


def test_the_index_is_cached_until_it_is_invalidated(tmp_path):
    write_capture(tmp_path / "sync" / "old", "2026-10-01T00:00:00+00:00", "old page")
    cached, uncached = EvidenceIndex(tmp_path), EvidenceIndex(tmp_path, ttl=0)
    assert cached.latest(URL)["text"] == uncached.latest(URL)["text"] == "old page"
    write_capture(tmp_path / "sync" / "new", "2026-10-02T00:00:00+00:00", "new page")
    assert cached.latest(URL)["text"] == "old page"
    assert uncached.latest(URL)["text"] == "new page"
    cached.invalidate()
    assert cached.latest(URL)["text"] == "new page"


def test_a_capture_is_stale_without_a_screenshot_or_when_older_than_the_offer(tmp_path):
    write_capture(tmp_path / "sync" / "e1", "2026-10-02T12:00:00.123456+00:00", "page")
    capture = EvidenceIndex(tmp_path).latest(URL)
    assert is_stale(None, "2026-10-01T00:00:00+00:00") is True
    assert is_stale({**capture, "screenshot_path": None}, "2026-10-01T00:00:00+00:00") is True
    assert is_stale(capture, "2026-10-01T00:00:00+00:00") is False
    assert is_stale(capture, "2026-10-02 12:00:01.12345+00") is True
    # 不同时区按同一时刻比较；没有时区的按 UTC
    assert is_stale(capture, "2026-10-02T19:00:00+08:00") is False
    assert is_stale(capture, datetime(2026, 10, 2, 13, 0)) is True
    assert is_stale(capture, datetime(2026, 10, 2, 11, 0, tzinfo=timezone.utc)) is False


def test_highlight_marks_every_written_form_of_the_offer_values():
    page = ("Botox package\nRegular $1,350.00, now $\n1,080\n.00\nSave 20% OFF\nPackage 1,350\n"
            "Filler $1000.00 or $1,000 or 1000")
    result = highlight(page, offer("Botox package $1350, 20% off\nFree facial $75", regular_price="1350.00",
                                   discount_price=1080, discount_percent=20.0,
                                   items=[{"unit_price": 1000}, {"unit_price": 12.5}, {"unit_price": None}]))
    assert result["amounts"] == [
        {"value": "$1350", "found": True}, {"value": "$75", "found": False}, {"value": "20%", "found": True},
        {"value": "$1080", "found": True}, {"value": "$1000", "found": True}, {"value": "$12.50", "found": False}]
    assert isinstance(result["html"], Markup)
    assert str(result["html"]) == (
        'Botox package\nRegular <mark class="hit">$1,350.00</mark>, now <mark class="hit">$1,080.00</mark>\n'
        'Save <mark class="hit">20%</mark> OFF\nPackage <mark class="hit">1,350</mark>\n'
        'Filler <mark class="hit">$1000.00</mark> or <mark class="hit">$1,000</mark> or <mark class="hit">1000</mark>')
    assert result["lines"] == [{"line": "Botox package $1350, 20% off", "traceable": True},
                               {"line": "Free facial $75", "traceable": False}]


def test_small_counts_and_phone_numbers_are_not_prices():
    page = "20 units, 350% more, call 800-555-1000, ends 10/1/2026"
    result = highlight(page, offer("Special", regular_price=1000, discount_price=20, discount_amount=350))
    assert found(result) == {"$1000": False, "$20": False, "$350": False}
    assert str(result["html"]) == page


def test_highlight_escapes_the_page_text():
    result = highlight('<script>alert("x")</script> & Peel $99', offer("Peel $99"))
    assert str(result["html"]) == ('&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; Peel '
                                   '<mark class="hit">$99</mark>')
