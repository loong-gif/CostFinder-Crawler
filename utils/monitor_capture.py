from __future__ import annotations

import os
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from utils import run_deadline
from utils.ego_browser import EGO_PROCESS_TIMEOUT_S
from utils.monitor_changes import mark_captured
from utils.monitor_event_queue import PAUSED_RETRY_LIMIT, configured_sources, retry_failed_scrape_urls
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import now
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation import rechecks_due, removed_until_recheck
from utils.monitor_retry_policy import retry_upstream
from utils.monitor_upstream_results import collect_results
from utils.service_endpoints import FIRECRAWL_URL
from utils.state_db import add_record


def capture_urls(root: Path, config: dict, quality_urls: set[str], changes: Mapping[str, Any], *, retry_only: bool,
                 capture_all: bool, started: datetime, paused_retry_limit: int = PAUSED_RETRY_LIMIT,
                 health_failures: Sequence[dict] = (), retry_due: set[str] | None = None) -> set[str] | None:
    """None 表示抓取配置里的全部页面。移出监控的来源到复查时间才抓取。"""
    if retry_only:
        unavailable = frozenset(row["service"] for row in health_failures)
        return retry_failed_scrape_urls(root, config, paused_limit=paused_retry_limit, at=started,
                                        changes=dict(changes), unavailable=unavailable, due=retry_due)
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
            changes: Mapping[str, Mapping[str, Any]], run_monitor: Callable, retry_only: bool = False) -> list[dict]:
    reports = []
    browser_cache: dict = {}
    change_urls = {normalize_source_url(url): url for url in changes}
    limits = RetryLimits(root)
    timeout = float(os.getenv("FIRECRAWL_HTTP_TIMEOUT_SECS", "120"))
    workers = int(os.getenv("FIRECRAWL_MONITOR_WORKERS", "3"))
    failed_upstreams = set()
    seen = set()
    for name in names:
        target_urls = list(dict.fromkeys(url for target in config["monitors"][name].get("targets", [])
                                        for url in target.get("urls", [])))
        filtered = {url for url in selected_urls if url in target_urls} if selected_urls is not None else None
        if retry_only and filtered is not None:
            filtered = {url for url in filtered if normalize_source_url(url) not in seen
                        and not limits.upstreams("scrape", url) & failed_upstreams}
        if filtered is not None and not filtered:
            continue
        if retry_only:
            ordered = [url for url in target_urls if filtered is None or url in filtered]
            pages = len(ordered[:limit] if limit else ordered)
            # HTTP 请求分线程运行，ego-lite 共用一个任务空间锁。保留 10 分钟给事件处理。
            while pages and not run_deadline.fits(600 + ceil(pages / max(1, workers)) * 4 * timeout
                                                  + pages * 2 * EGO_PROCESS_TIMEOUT_S):
                pages -= 1
            if not pages:
                continue
            filtered = set(ordered[:pages])
        matched = {url: changes[change_urls[key]] for url in target_urls
                   if (key := normalize_source_url(url)) in change_urls}
        with collect_results(capture=True) as calls:
            reports.append(run_monitor(config, name, api_url=FIRECRAWL_URL,
                api_key=os.getenv("FIRECRAWL_SELF_HOSTED_API_KEY", ""), state_dir=root,
                timeout=timeout, limit=limit, workers=workers, urls_filter=filtered,
                scan_images=config["monitors"][name].get("scan_images", True), browser_cache=browser_cache,
                changes=matched))
        limits.record_call_results(calls, stage="scrape")
        failed_upstreams.update(row["upstream"] for row in calls if row.get("backoff"))
        if retry_only:
            report = reports[-1]
            failed = {retry_upstream(row["error"], stage="scrape") for row in report["page_errors"]} - {None}
            at = datetime.now(timezone.utc)
            for upstream in failed - failed_upstreams:
                limits.record_upstream_result(upstream, at=at, succeeded=False)
            failed_upstreams.update(failed)
            seen.update(normalize_source_url(url) for url in report["successful_urls"])
            seen.update(normalize_source_url(row["url"]) for row in report["page_errors"])
    if reports:
        add_record(root, "capture_report", {"generated_at": now(), "reports": reports})
        # 抓取失败的变化页面不标记，下一轮仍在待抓取清单里
        mark_captured(root, changes, [change_urls[normalize_source_url(url)]
                                     for report in reports for url in report["enqueued_urls"]])
    return reports
