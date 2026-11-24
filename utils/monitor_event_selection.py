from __future__ import annotations

from pathlib import Path

from utils import state_docs
from utils.monitor_pending_sql import settle
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, now
from utils.monitor_price_writer_plan import normalize_source_url

FINISHED = {"completed", "superseded", "pending_sql", "excluded"}


def select_events(root: Path, limits: RetryLimits, *, retryable_only: bool,
                  configured_urls: set[str] | None, probes: set[str]) -> tuple[list, list[Path]]:
    """返回 (未结束的事件, 本轮处理的事件路径)。

    pending_sql 事件先按 SQL 文件的执行结果结算；不在监控配置里的来源的未结束事件记为 superseded；
    同一来源只保留最新事件。
    """
    monitored = {normalize_source_url(url) for url in configured_urls} if configured_urls is not None else None
    pending = []
    for path, event in state_docs.items(root / "events"):
        if event.get("status") == "pending_sql":
            # SQL 文件已由会话中的 agent 执行并移入 applied/ 则事件完成；文件丢失则重新渲染
            settled = settle(event["receipt"], root)
            if settled != "pending_sql":
                event["status"] = settled
                if settled == "retryable":
                    event.update(retry_reason="pending_sql_missing")
                    event.pop("receipt")
                atomic_json(path, event)
        if event.get("status") in FINISHED:
            continue
        if monitored is not None and normalize_source_url(event["url"]) not in monitored:
            event.update(status="superseded", superseded_reason="source_not_monitored", superseded_at=now())
            atomic_json(path, event)
            continue
        pending.append((event.get("created_at", ""), path, event))
    pending.sort(key=lambda row: row[0])
    latest = {}
    for _, path, event in pending:
        latest[normalize_source_url(event["url"])] = path
    selected = []
    for _, path, event in pending:
        if path != latest[normalize_source_url(event["url"])]:
            event.update(status="superseded", superseded_at=now())
            atomic_json(path, event)
        elif (retryable_only and limits.paused("processing", event["url"])
              and normalize_source_url(event["url"]) not in probes):
            # 暂停小时重试的来源只在本轮抓到新证据时选入，其余小时轮次不选入、不计入报告与退出码
            continue
        elif not retryable_only or event.get("status") == "retryable":
            selected.append(path)
    return pending, selected
