from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from utils import state_docs
from utils.monitor_changes import CHANGED, UNREACHABLE, load as load_changes
from utils.monitor_event_queue import PAUSED_RETRY_LIMIT, interleave, newest_evidence
from utils.monitor_fallback_routes import blocking_backoff
from utils.monitor_price_retry import EPOCH, RetryLimits
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation import removed_until_recheck
from utils.monitor_review_policy import awaits_human
from utils.monitor_sql_rejections import settle_event
from utils.pipeline_db import EVIDENCE_MAX_AGE

FINISHED = {"completed", "superseded", "pending_sql", "excluded"}


def select_events(root: Path, limits: RetryLimits, *, retryable_only: bool,
                  configured_urls: set[str] | None, probes: set[str], retry_due: set[str] | None = None,
                  unavailable: frozenset[str] = frozenset(), recovery_limit: int = PAUSED_RETRY_LIMIT) -> tuple[list, list[Path]]:
    """返回 (未结束的事件, 本轮处理的事件路径)。

    带 SQL 回执的事件先按文件的执行结果结算；不在监控配置里的来源的未结束事件记为 superseded；
    不属人工审查的审查事件改为待重试；同一来源只保留最新事件。回执里仍有文件在队列的事件本轮不处理。
    """
    monitored = {normalize_source_url(url) for url in configured_urls} if configured_urls is not None else None
    pending, queued, human = [], set(), set()
    for path, event in state_docs.items(root / "events"):
        if settle_event(root, path, event, limits):
            queued.add(path)
        if event.get("status") in FINISHED:
            continue
        if monitored is not None and normalize_source_url(event["url"]) not in monitored:
            event.update(status="superseded", superseded_reason="source_not_monitored", superseded_at=now())
            atomic_json(path, event)
            continue
        if event.get("status") == "review":
            if awaits_human(event, read_json(Path(event["plan_path"]))):
                human.add(path)
            else:
                event["status"] = "retryable"
                atomic_json(path, event)
        if path not in human:
            limits.remember_event_write_block(event)
            limits.identify_event_upstream(event)
        pending.append((event.get("created_at", ""), path, event))
    pending.sort(key=lambda row: row[0])
    latest = {}
    for _, path, event in pending:
        latest[normalize_source_url(event["url"])] = path
    ordinary, recovery = [], []
    at = datetime.now(timezone.utc)
    removed = removed_until_recheck(root, at)
    evidence = None
    changes = None
    outages = limits.upstream_retries()
    for _, path, event in pending:
        key = normalize_source_url(event["url"])
        if path != latest[key]:
            event.update(status="superseded", superseded_at=now())
            atomic_json(path, event)
            continue
        if path in queued or key in removed or (retryable_only and path in human):
            continue
        block = limits.write_block(event["url"]) if path not in human else None
        change = {**(event.get("firecrawl") or {}), "change_type": event.get("change_type")}
        if block:
            if changes is None:
                changes = {normalize_source_url(url): {**row["last_change"], "change_type": CHANGED}
                           for url, row in load_changes(root)["pages"].items() if row.get("last_change")}
            change = changes.get(key, change)
            if not limits.write_block_released(block, change):
                continue
        row = limits.get("processing", event["url"])
        upstreams = limits.upstreams("processing", event["url"])
        paused = limits.paused("processing", event["url"])
        pending_retry = (retryable_only and event.get("status") == "pending"
                         and (paused or key in probes or event.get("change_type") in {CHANGED, UNREACHABLE}))
        if retryable_only and event.get("status") != "retryable" and not (pending_retry or block):
            continue
        # 重抓与处理可能分属两轮。上次处理失败后取得的证据只可用到下次实际失败为止。
        if paused or pending_retry or block or upstreams or event.get("retry_reason") == "fresh_scrape_required":
            if evidence is None:
                evidence = newest_evidence(root)
            if key not in evidence:
                continue
            captured, artifact = evidence[key]
            if not at - EVIDENCE_MAX_AGE <= captured <= at:
                continue
            if paused and captured <= datetime.fromisoformat(row["last_failed_at"]):
                continue
            if event.get("fresh_evidence_after") and captured <= datetime.fromisoformat(event["fresh_evidence_after"]):
                continue
            if block and change.get("check_id") and change.get("finished_at"):
                if captured < datetime.fromisoformat(change["finished_at"]):
                    continue
            if (pending_retry and not paused) or block or upstreams:
                event.update(artifact_path=str(artifact), artifact_id=artifact.stem)
                if block and event.get("status") not in {"retryable", "review"}:
                    event["status"] = "retryable"
                atomic_json(path, event)
        if retry_due is not None and retryable_only:
            retry_due.add(event["url"])
        retry_at = {name for name in upstreams if outages.get(name, {}).get("retry_at")}
        if retry_at or (retryable_only and (paused or upstreams or block)):
            if unavailable & (upstreams | {"egress-proxy"}) or blocking_backoff(retry_at, outages, at):
                continue
            attempted = datetime.fromisoformat(row["last_failed_at"]) if row else EPOCH
            recovery.append((attempted, path, retry_at))
        else:
            deferred = event.get("budget_deferred_at") or (
                event.get("created_at") if event.get("retry_reason") == "run_budget_exhausted" else "")
            ordinary.append((0 if deferred else 1, deferred or "", path))
    ordinary = [path for _, _, path in sorted(ordinary)]
    batch, used = [], set()
    for _, path, upstreams in sorted(recovery):
        if len(batch) >= max(0, min(recovery_limit, PAUSED_RETRY_LIMIT)):
            break
        if upstreams & used:
            continue
        used.update(upstreams)
        batch.append(path)
    return pending, interleave(ordinary, batch)
