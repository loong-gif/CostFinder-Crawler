from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from utils import state_docs
from utils.deployed_version import deployed_at
from utils.monitor_changes import CHANGED, UNREACHABLE
from utils.monitor_event_queue import newest_evidence
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation import removed_until_recheck
from utils.monitor_review_policy import awaits_human
from utils.monitor_sql_rejections import settle_event
from utils.pipeline_db import EVIDENCE_MAX_AGE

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
    at = datetime.now(timezone.utc)
    removed = removed_until_recheck(root, at)
    evidence = None
    for _, path, event in pending:
        key = normalize_source_url(event["url"])
        if path != latest[key]:
            event.update(status="superseded", superseded_at=now())
            atomic_json(path, event)
            continue
        if (event.get("receipt") or {}).get("blocked_version") and event["receipt"]["blocked_version"] == deployed_at():
            continue
        if path in queued or key in removed:
            continue
        paused = limits.paused("processing", event["url"])
        pending_retry = (retryable_only and event.get("status") == "pending"
                         and (paused or key in probes or event.get("change_type") in {CHANGED, UNREACHABLE}))
        if retryable_only and event.get("status") != "retryable" and not pending_retry:
            continue
        # 重抓与处理可能分属两轮。上次处理失败后取得的证据只可用到下次实际失败为止。
        if paused or pending_retry or event.get("retry_reason") == "fresh_scrape_required":
            if evidence is None:
                evidence = newest_evidence(root)
            if key not in evidence:
                continue
            captured, artifact = evidence[key]
            if not at - EVIDENCE_MAX_AGE <= captured <= at:
                continue
            if paused and captured <= datetime.fromisoformat(limits.get("processing", event["url"])["last_failed_at"]):
                continue
            if event.get("fresh_evidence_after") and captured <= datetime.fromisoformat(event["fresh_evidence_after"]):
                continue
            if pending_retry and not paused and event.get("artifact_path") != str(artifact):
                event.update(artifact_path=str(artifact), artifact_id=artifact.stem)
                atomic_json(path, event)
        selected.append(path)
    return pending, selected
