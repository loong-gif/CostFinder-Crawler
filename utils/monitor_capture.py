"""监控抓取阶段：选出本轮要抓的页面，逐个监控组抓取；Firecrawl 判定有变化的页面入队处理。"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from utils.monitor_changes import due_again, mark_captured
from utils.monitor_event_queue import retry_failed_scrape_urls
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import now
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_queue import config_urls
from utils.monitor_remediation import rechecks_due, removed_until_recheck
from utils.service_endpoints import FIRECRAWL_URL
from utils.state_db import add_record


def capture_urls(root: Path, config: dict, quality_urls: set[str], changes: Mapping[str, Any], *, retry_only: bool,
                 capture_all: bool, started: datetime) -> set[str] | None:
    """None 表示抓取配置里的全部页面。移出监控的来源到复查时间才抓取。"""
    if retry_only:
        selected = retry_failed_scrape_urls(root, config)
    elif capture_all:
        return None
    else:
        # 每天运行：抓 Firecrawl 判定有变化的页面、到期活动与数据质量复查要求的页面，以及暂停小时重试的页面：
        # 抓取阶段暂停的每天抓一次（站点失败按天计数）；处理阶段暂停的按 due_again（页面有变化或满 7 天）
        configured = set(config_urls(config))
        sources = RetryLimits(root).paused_sources()
        failed_processing = {normalize_source_url(row["url"]): row["last_failed_at"] for row in sources
                             if row["retry_stage"] == "processing"}
        paused = ({row["url"] for row in sources if row["retry_stage"] == "scrape"}
                  | due_again(root, [row["url"] for row in sources if row["retry_stage"] == "processing"],
                              failed_processing, started)) & configured
        rechecks = {url for url in configured if normalize_source_url(url) in rechecks_due(root, started)}
        selected = (set(changes) & configured) | quality_urls | paused | rechecks
    removed = removed_until_recheck(root, started)
    return {url for url in selected if normalize_source_url(url) not in removed}


def capture(root: Path, config: dict, names: list[str], selected_urls: set[str] | None, *, limit: int | None,
            changes: Mapping[str, Mapping[str, Any]], run_monitor: Callable) -> list[dict]:
    reports = []
    browser_cache: dict = {}
    for name in names:
        target_urls = {url for target in config["monitors"][name].get("targets", []) for url in target.get("urls", [])}
        filtered = {url for url in selected_urls if url in target_urls} if selected_urls is not None else None
        if filtered is not None and not filtered:
            continue
        reports.append(run_monitor(config, name, api_url=FIRECRAWL_URL,
            api_key=os.getenv("FIRECRAWL_SELF_HOSTED_API_KEY", ""), state_dir=root,
            timeout=float(os.getenv("FIRECRAWL_HTTP_TIMEOUT_SECS", "120")), limit=limit,
            workers=int(os.getenv("FIRECRAWL_MONITOR_WORKERS", "3")), urls_filter=filtered,
            scan_images=config["monitors"][name].get("scan_images", True), browser_cache=browser_cache,
            changes=changes))
    if reports:
        add_record(root, "capture_report", {"generated_at": now(), "reports": reports})
        # 抓取失败的变化页面不标记，下一轮仍在待抓取清单里
        mark_captured(root, changes, [url for report in reports for url in report["enqueued_urls"]])
    return reports
