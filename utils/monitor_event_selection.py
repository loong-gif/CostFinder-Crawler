from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from utils import state_docs
from utils.monitor_event_queue import evidence_after, needs_capture, newest_evidence, usable_capture
from utils.monitor_remediation import removed_until_recheck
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
            queued.add(normalize_source_url(event["url"]))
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
    at = datetime.now(timezone.utc)
    removed = removed_until_recheck(root, at)
    evidence = None
    for _, path, event in pending:
        key = normalize_source_url(event["url"])
        if key in queued or key in removed:
            continue
        if path != latest[key]:
            event.update(status="superseded", superseded_at=now())
            atomic_json(path, event)
            continue
        if event["status"] == "review" and (retryable_only or key not in probes):
            continue
        if limits.blocked(event, at):
            continue
        deferred = event.get("budget_deferred_at") or (
            event.get("created_at") if event.get("retry_reason") == "run_budget_exhausted" else None)
        if event["status"] != "review" and (limits.paused("processing", event["url"])
                or event.get("fresh_evidence_after") or event.get("retry_reason") == "fresh_scrape_required"
                or (retryable_only and needs_capture(event))):
            if evidence is None:
                evidence = newest_evidence(root)
            after = evidence_after(event, limits)
            if key not in evidence:
                continue
            captured, artifact = evidence[key]
            if not usable_capture(captured, after, at):
                continue
            event.update(status="retryable", artifact_path=str(artifact), artifact_id=artifact.stem,
                         fresh_evidence_after=after.isoformat(), retry_reason="fresh_scrape_required")
            atomic_json(path, event)
            probes.add(key)
        selected.append((not deferred, deferred or "", path))
    selected.sort(key=lambda row: row[:2])
    return pending, [path for _, _, path in selected]
