"""监控抓取阶段每个页面的可见性证据：爬虫内容经 CSS 层叠判定完全可见时直接作为证据。

抓取阶段不渲染：判定不了的页面没有可见性证据，只有入队处理的事件在处理时由 ego-lite 渲染
（run_monitor_price_sync.prepare_event）。抓取的页面多数不处理，渲染每页约半分钟，fastMode 只要几秒。
"""
from __future__ import annotations

from urllib.parse import urlsplit

from utils.crawler_visibility import assess_page, price_lines
from utils.crawler_visibility_fetch import fetch_stylesheets
from utils.monitor_visibility_evidence import CRAWLER_WIDTH, CrawlerVisibility, visibility_source

# 商品页与商品集合页的规格选项只能在浏览器里逐个选择截图
PRODUCT_PATH_PARTS = ("/products/", "/collections/")
RENDER_AT_PROCESSING = "render_at_processing"


def _crawl_reasons(url: str, page, data: dict) -> tuple[str, ...]:
    """爬虫结果本身不能作为证据的原因：抓取失败、非 2xx（含 404/410 下架与 ego-lite 兜底抓取）、商品规格页。"""
    if page.status == "error":
        return ("scrape_failed",)
    status = (data.get("metadata") or {}).get("statusCode")
    if not (isinstance(status, int) and 200 <= status < 300):
        return ("crawl_status_not_ok",)
    if any(part in urlsplit(url).path for part in PRODUCT_PATH_PARTS):
        return ("product_variants_require_browser",)
    return ()


def _visibility(url: str, page, data: dict, raw_html: str) -> dict:
    reasons = _crawl_reasons(url, page, data)
    if not reasons:
        metadata = data["metadata"]
        final_url = metadata.get("url") or url
        assessment = assess_page(page.markdown, raw_html, price_lines(page.markdown), page_url=final_url,
                                 stylesheets=fetch_stylesheets(final_url, raw_html), width=CRAWLER_WIDTH)
        if not assessment.needs_browser:
            evidence = CrawlerVisibility(url=url, final_url=final_url, http_status=metadata["statusCode"],
                                         title=str(metadata.get("title") or ""), text=assessment.visible_text,
                                         context_digest=assessment.visible_digest, captured_at=page.captured_at)
            return {"browser": evidence.as_json(), "crawler_reasons": []}
        reasons = assessment.reasons
    return {"crawler_reasons": list(reasons)}


def page_visibility(url: str, page, cache: dict) -> dict:
    """返回 {"browser": 爬虫证据, "crawler_reasons": []}；判定不了时只有 {"crawler_reasons": [...]}。

    同一轮运行里同一地址只判定一次（cache 跨监控组共用）。
    """
    data = (page.response or {}).get("data") or {}
    raw_html = data.pop("rawHtml", "")  # 判定之后不再需要，证据文件不保存整页 HTML
    if url not in cache:
        cache[url] = _visibility(url, page, data, raw_html)
    return cache[url]


def visibility_row(url: str, result: dict) -> dict:
    """运行报告里每个页面的可见性证据来源与状态；没有爬虫证据的页面记为 RENDER_AT_PROCESSING。"""
    browser = result.get("browser") or {}
    return {"url": url, "visibility_source": visibility_source(browser) if browser else RENDER_AT_PROCESSING,
            "accessible": browser.get("accessible") is True, "complete": browser.get("complete") is True,
            "http_status": browser.get("http_status"), "image_review_required": browser.get("image_review_required"),
            "crawler_reasons": result["crawler_reasons"]}
