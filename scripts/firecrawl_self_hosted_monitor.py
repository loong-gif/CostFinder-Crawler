"""Capture monitor pages through the self-hosted Firecrawl and save their evidence.

Which pages changed is decided by Firecrawl's own /v2/monitor (utils/monitor_changes.py). This module only captures:
it scrapes each selected page (Firecrawl fastMode, ego-lite when that yields no content), collects visibility evidence,
saves the capture record and queues a processing event for the pages it is given as changed.
"""
from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.ego_browser import BrowserScrapeFailed, ego_scrape  # noqa: E402
from utils.egress_proxy import route_if_blocked  # noqa: E402
from utils.firecrawl_client import fetched_content, page_gone  # noqa: E402
from utils.monitor_capture_record import record_page  # noqa: E402
from utils.monitor_page_visibility import page_visibility, visibility_row  # noqa: E402
from utils.monitor_price_store import atomic_json  # noqa: E402
from utils.monitor_review_policy import failure_item  # noqa: E402


@dataclass(frozen=True)
class PageResult:
    url: str
    status: str  # captured | error
    error: str | None = None
    markdown: str = ""
    response: dict[str, Any] | None = None
    failed_attempts: tuple[dict[str, Any], ...] = ()
    captured_at: str = ""


class ScrapeFailure(RuntimeError):
    def __init__(self, reason: str, raw_response: dict[str, Any]):
        super().__init__(reason)
        self.raw_response = raw_response


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def response_markdown(payload: dict[str, Any]) -> str:
    data = payload.get("data") if isinstance(payload, dict) else None
    body = data if isinstance(data, dict) else payload
    return str(body.get("markdown") or "") if isinstance(body, dict) else ""


def fast_mode_result(response: requests.Response) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """fastMode 的响应体与其中的 data；响应不是 JSON 时保存状态码和正文开头。"""
    try:
        payload = response.json()
    except ValueError:
        payload = {"http_status": response.status_code, "body": response.text[:2000]}
    return payload, payload.get("data") if response.ok and isinstance(payload.get("data"), dict) else None


class SelfHostedMonitor:
    def __init__(self, api_url: str, api_key: str, timeout: float, state_dir: Path) -> None:
        self.api_url = api_url.rstrip("/")
        self.headers = {"Content-Type": "application/json"}
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"
        self.timeout = timeout
        self.state_dir = state_dir

    def _fast_mode(self, url: str) -> requests.Response:
        return requests.post(
            f"{self.api_url}/v1/scrape",
            headers=self.headers,
            json={
                "url": url,
                "formats": ["markdown", "rawHtml"],
                "onlyMainContent": True,
                "excludeTags": ["nav", "footer", "script", "style", "noscript"],
                "fastMode": True,
            },
            timeout=self.timeout,
        )

    def scrape_document(self, url: str) -> dict[str, Any]:
        """先 Firecrawl fastMode；拿不到正文（请求失败、拦截页、空正文）时由 ego-lite 渲染。

        Firecrawl 的浏览器引擎（容器内 Chromium）在本主机的 WSL1 上会卡住并把其他页面的内容返回给当前请求，
        不再使用。404/410 是页面下架的证据，照常返回 Firecrawl 的结果。
        fastMode 失败且本机直连不上该网站时，它的域名改经住宅代理出网（utils/egress_proxy.py），再抓一次。
        """
        response = self._fast_mode(url)
        payload, data = fast_mode_result(response)
        if not (data is not None and (page_gone(data) or fetched_content(data))) and route_if_blocked(self.state_dir, url):
            response = self._fast_mode(url)
            payload, data = fast_mode_result(response)
        if data is not None and page_gone(data):
            if not response_markdown(payload).strip():
                raise ScrapeFailure("firecrawl_empty_markdown", payload)
            return payload
        if data is not None and fetched_content(data):
            return payload
        try:
            rendered = ego_scrape(url)
        except BrowserScrapeFailed as exc:
            raise ScrapeFailure("ego_scrape_failed", {"fast_mode": {"http_status": response.status_code, "body": payload},
                                                      "ego_error": str(exc)}) from None
        return {"success": True, "data": rendered}


def load_config(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("unsupported monitor config schema_version")
    if not isinstance(payload.get("monitors"), dict) or not payload["monitors"]:
        raise ValueError("monitor config contains no monitors")
    return payload


def scrape_pages(monitor: SelfHostedMonitor, urls: list[str], workers: int = 5) -> tuple[PageResult, ...]:
    """每页最多抓两次；每次失败的原始响应都留在 failed_attempts。"""
    def scrape_one(url: str) -> PageResult:
        last_error = "firecrawl_scrape_failed"
        failed_attempts = []
        for attempt in range(2):
            try:
                payload = monitor.scrape_document(url)
                return PageResult(url=url, status="captured", markdown=response_markdown(payload), response=payload,
                                  failed_attempts=tuple(failed_attempts), captured_at=utc_now())
            except Exception as exc:  # one bad page must not stop the batch
                last_error = str(exc)[:500]
                if isinstance(exc, requests.RequestException):
                    last_error = type(exc).__name__
                failed_attempts.append({"error": last_error, "raw_response": getattr(exc, "raw_response", None)})
                if attempt == 0:
                    time.sleep(1)
        return PageResult(url=url, status="error", error=last_error, failed_attempts=tuple(failed_attempts))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        return tuple(executor.map(scrape_one, urls))


def capture_visible_pages(monitor: SelfHostedMonitor, urls: list[str], cache: dict | None,
                          workers: int) -> tuple[list[PageResult], dict[str, dict]]:
    """逐页抓取，爬虫 HTML 经 CSS 判定完全可见时一并留下可见性证据；抓取阶段不渲染（见 utils/monitor_page_visibility）。

    cache 由同一轮运行的各监控组共用，同一地址只判定一次。
    """
    cache = {} if cache is None else cache

    def capture_one(url):
        page = scrape_pages(monitor, [url], workers=1)[0]
        try:
            rendered = page_visibility(url, page, cache)
        except Exception as exc:
            failure = failure_item(exc)
            reason = failure["reason"]
            failed_attempts = (*page.failed_attempts,
                               {"error": reason, "raw_response": page.response, "failure": failure})
            failed_page = PageResult(url=url, status="error", error=reason, markdown=page.markdown,
                                     response=page.response, failed_attempts=failed_attempts,
                                     captured_at=page.captured_at)
            return failed_page, {"crawler_reasons": [reason]}
        return page, rendered
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        captured = list(executor.map(capture_one, urls))
    return [page for page, _ in captured], {page.url: result for page, result in captured}


def run_monitor(config: dict[str, Any], name: str, *, api_url: str, api_key: str, state_dir: Path, timeout: float,
                limit: int | None, workers: int, urls_filter: set[str] | None = None, scan_images: bool = False,
                browser_cache: dict | None = None, changes: Mapping[str, Mapping[str, Any]] | None = None
                ) -> dict[str, Any]:
    """抓取监控组 name 里 urls_filter 选中的页面并保存证据；changes 里的页面（Firecrawl 判定的变化）入队处理。"""
    definition = config["monitors"][name]
    urls = [url for target in definition.get("targets", []) for url in target.get("urls", [])]
    if urls_filter is not None:
        urls = [url for url in urls if url in urls_filter]
    urls = urls[:limit] if limit else urls
    monitor = SelfHostedMonitor(api_url, api_key, timeout, state_dir)
    # 不核验可见性的监控组（会员页）只抓取，browser_results 为 None
    pages, browser_results = (capture_visible_pages(monitor, urls, browser_cache, workers) if scan_images
                              else (list(scrape_pages(monitor, urls, workers=workers)), None))
    changes = changes or {}
    enqueued = []
    for page in pages:
        if page.failed_attempts:
            atomic_json(state_dir / "failed_evidence" / (uuid4().hex + ".json"),
                        {"url": page.url, "captured_at": utc_now(), "error": page.error,
                         "failed_attempts": list(page.failed_attempts)})
        if page.status == "error":
            continue
        rendered = None if browser_results is None else browser_results[page.url]
        if record_page(name, page, rendered, state_dir, changes.get(page.url)):
            enqueued.append(page.url)
    statuses = Counter(page.status for page in pages)
    return {
        "monitor_name": name,
        "total_pages": len(pages),
        "captured": statuses["captured"],
        "error": statuses["error"],
        "meaningful_events": len(enqueued),
        "enqueued_urls": enqueued,
        "page_errors": [{"url": page.url, "error": page.error} for page in pages if page.status == "error"],
        "successful_urls": [page.url for page in pages if page.status != "error"],
        "visibility": [visibility_row(url, row) for url, row in (browser_results or {}).items()],
    }


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._") or "monitor"
