from __future__ import annotations

from pathlib import Path

from utils import state_docs
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_review_policy import awaits_human
from utils.monitor_sql_rejections import settle_event

FINISHED = {"completed", "superseded", "pending_sql", "excluded"}


def select_events(root: Path, limits: RetryLimits, *, retryable_only: bool,
                  configured_urls: set[str] | None, probes: set[str]) -> tuple[list, list[Path]]:
    """返回 (未结束的事件, 本轮处理的事件路径)。

    带 SQL 回执的事件先按文件的执行结果结算；不在监控配置里的来源的未结束事件记为 superseded；
    不属人工审查的审查事件改为待重试；同一来源只保留最新事件。回执里仍有文件在队列的事件本轮不处理。
    """
    monitored = {normalize_source_url(url) for url in configured_urls} if configured_urls is not None else None
    pending, queued = [], set()
    for path, event in state_docs.items(root / "events"):
        if settle_event(root, path, event, limits):
            queued.add(path)
        if event.get("status") in FINISHED:
            continue
        if monitored is not None and normalize_source_url(event["url"]) not in monitored:
            event.update(status="superseded", superseded_reason="source_not_monitored", superseded_at=now())
            atomic_json(path, event)
            continue
        if event.get("status") == "review" and not awaits_human(event, read_json(Path(event["plan_path"]))):
            # 存量审查事件里的代码异常与写入拦截不需要人工决定：原样重试
            event["status"] = "retryable"
            atomic_json(path, event)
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
        elif path not in queued and (not retryable_only or event.get("status") == "retryable"):
            selected.append(path)
    return pending, selected
