from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from utils.monitor_changes import mark_captured
from utils.monitor_event_queue import PAUSED_RETRY_LIMIT, configured_sources, retry_failed_scrape_urls
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import now
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation import rechecks_due, removed_until_recheck
from utils.service_endpoints import FIRECRAWL_URL
from utils.state_db import add_record


def capture_urls(root: Path, config: dict, quality_urls: set[str], changes: Mapping[str, Any], *, retry_only: bool,
                 capture_all: bool, started: datetime, paused_retry_limit: int = PAUSED_RETRY_LIMIT) -> set[str] | None:
    """None 表示抓取配置里的全部页面。移出监控的来源到复查时间才抓取。"""
    if retry_only:
        return retry_failed_scrape_urls(root, config, paused_limit=paused_retry_limit, at=started)
    removed = removed_until_recheck(root, started)
    if capture_all and not removed:
        return None
    configured = configured_sources(config)
    if capture_all:
        return {url for key, url in configured.items() if key not in removed}
    selected = {normalize_source_url(url) for url in set(changes) | quality_urls}
    selected.update(normalize_source_url(row["url"]) for row in RetryLimits(root).paused_sources()
                    if row["retry_stage"] == "scrape")
    selected.update(rechecks_due(root, started))
    return {configured[key] for key in selected - removed if key in configured}


def capture(root: Path, config: dict, names: list[str], selected_urls: set[str] | None, *, limit: int | None,
            changes: Mapping[str, Mapping[str, Any]], run_monitor: Callable) -> list[dict]:
    reports = []
    browser_cache: dict = {}
    change_urls = {normalize_source_url(url): url for url in changes}
    for name in names:
        target_urls = {url for target in config["monitors"][name].get("targets", []) for url in target.get("urls", [])}
        filtered = {url for url in selected_urls if url in target_urls} if selected_urls is not None else None
        if filtered is not None and not filtered:
            continue
        matched = {url: changes[change_urls[key]] for url in target_urls
                   if (key := normalize_source_url(url)) in change_urls}
        reports.append(run_monitor(config, name, api_url=FIRECRAWL_URL,
            api_key=os.getenv("FIRECRAWL_SELF_HOSTED_API_KEY", ""), state_dir=root,
            timeout=float(os.getenv("FIRECRAWL_HTTP_TIMEOUT_SECS", "120")), limit=limit,
            workers=int(os.getenv("FIRECRAWL_MONITOR_WORKERS", "3")), urls_filter=filtered,
            scan_images=config["monitors"][name].get("scan_images", True), browser_cache=browser_cache,
            changes=matched))
    if reports:
        add_record(root, "capture_report", {"generated_at": now(), "reports": reports})
        # 抓取失败的变化页面不标记，下一轮仍在待抓取清单里
        mark_captured(root, changes, [change_urls[normalize_source_url(url)]
                                     for report in reports for url in report["enqueued_urls"]])
    return reports
