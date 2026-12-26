# 监控事件入队：到期活动核验、数据质量复查、失败页面的小时重试选择，以及已核验批次的回读确认。
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path

from utils import promotion_rules
from utils.monitor_changes import due_again
from utils.monitor_fallback_routes import blocking_backoff
from utils.monitor_price_retry import EPOCH, RetryLimits
from utils.monitor_queue import config_urls
from utils.monitor_remediation import removed_until_recheck
from utils.pipeline_db import EVIDENCE_MAX_AGE
from utils.monitor_price_store import atomic_json, digest, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils import state_docs
from utils.state_db import add_record

# 小时重试抓取上限。常规与恢复队列各取一项，剩余名额由仍有待处理来源的队列使用。
# 按约 266 个暂停来源估算，12 次小时任务约有 288 个补抓名额。
PAUSED_RETRY_LIMIT = 24
# 处理暂停来源补抓间隔：短于证据有效期，便于跨轮续用合格证据。
PAUSED_INTERVAL = timedelta(hours=12)
# QA 看板写入的人工复查请求（utils/qa_dashboard_actions.submit_recheck），相对状态目录
RECHECK_REQUEST_DIR = Path("data_quality") / "recheck_requests"


def usable_capture(captured: datetime, after: datetime, at: datetime) -> bool:
    """抓取时间晚于所需证据时间、不晚于当前、且仍在证据有效期内。"""
    return after < captured <= at and at - captured <= EVIDENCE_MAX_AGE


def fresh_evidence(root: Path, url: str, after: str) -> Path:
    """同一来源晚于 after、24 小时内的最新抓取证据；没有即该事件仍需新抓取。"""
    threshold = datetime.fromisoformat(after.replace("Z", "+00:00"))
    at = datetime.now(timezone.utc)
    newest = None
    for path, artifact in state_docs.items(root / "evidence"):
        if normalize_source_url(artifact["url"]) != normalize_source_url(url):
            continue
        captured = datetime.fromisoformat(artifact["captured_at"].replace("Z", "+00:00"))
        if usable_capture(captured, threshold, at):
            if newest is None or captured > newest[0]:
                newest = (captured, path)
    if newest is None:
        raise RuntimeError("fresh_scrape_required")
    return newest[1]


def verified_batch_results(root: Path, snapshot: dict) -> list[dict]:
    """Acknowledge applied fields against today's DB without replaying old DML.

    Receipts cover specific records. Unresolved offers on the same page still
    require review; a prior partial batch does not prove page completeness.
    """
    results = []
    for receipt in read_json(root / "verified_batch_receipts.json", []):
        matches, differences = [], []
        for expected in receipt["records"]:
            actual = next((row for row in snapshot.get(expected["group"], [])
                           if row[expected["pk"]] == expected["id"]), None)
            changed = [field for field, value in expected["values"].items()
                       if actual is None or actual.get(field) != value]
            ref = {"group":expected["group"], "id":expected["id"]}
            if changed:
                differences.append({**ref, "fields":changed})
            else:
                matches.append(ref)
        results.append({"batch_id":receipt["batch_id"],"url":receipt["url"],
                        "verified_at":receipt["verified_at"],"database_read_at":now(),
                        "status":"already_synchronized" if not differences else "changed_since_verification",
                        "confirmed_records":matches,"changed_records":differences,
                        "evidence_paths":receipt.get("evidence_paths",[])})
    return results


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def configured_sources(config: dict) -> dict[str, str]:
    """同一来源也在追加的复查队列里时，沿用原监控桶的 URL。"""
    sources = {}
    for url in config_urls(config):
        sources.setdefault(normalize_source_url(url), url)
    return sources


def interleave(ordinary: list, recovery: list) -> list:
    return [entry for pair in zip_longest(ordinary, recovery) for entry in pair if entry is not None]


def retry_failed_scrape_urls(root: Path, config: dict, paused_limit: int = PAUSED_RETRY_LIMIT, *,
                             at: datetime | None = None, changes: dict | None = None,
                             unavailable: frozenset[str] = frozenset(), due: set[str] | None = None) -> set[str]:
    """选择小时抓取批次。due 如有传入，同时收集本轮等待抓取的全部来源。"""
    at = at or datetime.now(timezone.utc)
    configured = configured_sources(config)
    limits = RetryLimits(root)
    successes = limits.refresh_scrapes(configured.values())
    removed = removed_until_recheck(root, at)
    for key in removed:
        configured.pop(key, None)
    needed = set(limits.state["scrape"])
    refresh = set()
    events = [(path, event) for path, event in state_docs.items(root / "events")
              if event.get("status") not in {"completed", "superseded", "pending_sql", "excluded"}]
    for _, event in events:
        limits.remember_event_write_block(event)
        limits.identify_event_upstream(event)
    for _, event in events:
        key = normalize_source_url(event["url"])
        if event.get("status") == "retryable" and event.get("retry_reason") == "fresh_scrape_required":
            after = event.get("fresh_evidence_after")
            if (not after or key not in successes or successes[key] <= _parse_time(after)
                    or not at - EVIDENCE_MAX_AGE <= successes[key] <= at):
                needed.add(key)
        if limits.upstreams("processing", event["url"]) or limits.write_block(event["url"]):
            latest = successes.get(key, EPOCH)
            row = limits.get("processing", event["url"])
            after = _parse_time(row["last_failed_at"]) if limits.paused("processing", event["url"]) else EPOCH
            if latest <= after or not at - EVIDENCE_MAX_AGE <= latest <= at:
                refresh.add(key)
    changed = {normalize_source_url(url): item for url, item in (changes or {}).items()}
    ordinary, recovery = [], []
    outages = limits.upstream_retries()
    probes = set()
    recaptures = set(limits.due_recaptures(successes, removed, at))
    attempts = {key: _parse_time(row["last_failed_at"]) for key, row in limits.state["scrape"].items()}
    for key in sorted(configured, key=lambda key: (max(attempts.get(key, EPOCH), successes.get(key, EPOCH)), key)):
        url = configured[key]
        block = limits.write_block(url)
        change = changed.get(key)
        if block and not limits.write_block_released(block, change):
            continue
        if block and change and change.get("check_id"):
            refresh.add(key)
        upstream = limits.upstreams("scrape", url)
        downstream = limits.upstreams("processing", url)
        paused = limits.paused("scrape", url) or limits.paused("processing", url)
        if key not in recaptures and key not in refresh and (key not in needed or (paused and not upstream)):
            continue
        if due is not None:
            due.add(url)
        dependencies = upstream | downstream
        if unavailable & ({"firecrawl", "egress-proxy"} | dependencies):
            continue
        # 与处理阶段共用备用通道判断，仍限制每个退避接口每批一个探测来源。
        retry_at = {name for name in dependencies if outages.get(name, {}).get("retry_at")}
        if probes & retry_at or blocking_backoff(retry_at, outages, at):
            continue
        probes.update(retry_at)
        group = recovery if upstream or downstream or paused or block else ordinary
        group.append(url)
    return set(interleave(ordinary, recovery[:max(0, paused_limit)])[:PAUSED_RETRY_LIMIT])


def expired_active_promotion_urls(snapshot: dict) -> set[str]:
    """Source URLs for promotions that are still active but past campaign_end_date."""
    today = promotion_rules.today()
    urls: set[str] = set()
    for promotion in snapshot.get("promotions", []):
        if promotion.get("is_active") is not True or not promotion.get("source_url"):
            continue
        end_date = str(promotion.get("campaign_end_date") or "")[:10]
        try:
            if end_date and date.fromisoformat(end_date) < today:
                urls.add(promotion["source_url"])
        except ValueError:
            continue
    return urls


def enqueue_expired_campaign_checks(root: Path, snapshot: dict, config: dict) -> int:
    """Queue one fresh evidence check for each active, dated campaign that expired."""
    today = datetime.now().astimezone().date()
    newest: dict[str, tuple[datetime, Path, str]] = {}
    for path, artifact in state_docs.items(root / "evidence"):
        try:
            captured = datetime.fromisoformat(str(artifact["captured_at"]).replace("Z", "+00:00"))
            if captured.astimezone().date() != today:
                continue
            url = artifact["url"]
            key = normalize_source_url(url)
            if key not in newest or captured > newest[key][0]:
                newest[key] = (captured, path, url)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    events_dir = root / "events"
    existing_ids = {path.stem for path, _ in state_docs.items(events_dir)}
    queued = 0
    for promotion in snapshot.get("promotions", []):
        if promotion.get("is_active") is not True:
            continue
        end_date = str(promotion.get("campaign_end_date") or "")[:10]
        try:
            if not end_date or date.fromisoformat(end_date) >= today:
                continue
        except ValueError:
            continue
        url = promotion.get("source_url")
        try:
            key = normalize_source_url(url)
        except ValueError:
            continue
        if key not in newest:
            continue
        event_id = digest(["campaign-expiry", promotion["promotion_id"], end_date, newest[key][1].stem])
        if event_id in existing_ids:
            continue
        artifact_path = newest[key][1]
        event = {"event_id":event_id,"url":url,"promotion_id":promotion["promotion_id"],
                 "artifact_id":artifact_path.stem,"artifact_path":str(artifact_path),
                 "status":"pending","change_type":"campaign_expiry_check",
                 "created_at":now(),"expired_campaign_end_date":end_date}
        atomic_json(events_dir / (event_id+".json"),event)
        queued += 1
    return queued


def data_quality_recheck_urls(root: Path, at: datetime | None = None) -> set[str]:
    """复查队列中待处理的促销来源；已复查过的来源按 due_again（页面有变化或满 7 天）再复查，审核每天重新请求不算。"""
    queue = read_json(root / "data_quality" / "recheck_queue.json", {})
    entries = queue.get("entries", []) if isinstance(queue, dict) else queue
    urls = {row["source_url"] for row in entries if row.get("source_kind") == "promotion"
            and row.get("status") in {"pending", "review"} and row.get("source_url")}
    last_attempt: dict[str, str] = {}
    for _, event in state_docs.items(root / "events"):
        if event.get("change_type") == "data_quality_recheck" and event.get("created_at"):
            key = normalize_source_url(event["url"])
            last_attempt[key] = max(last_attempt.get(key, ""), event["created_at"])
    return due_again(root, urls, last_attempt, at)


def newest_evidence(root: Path, day: date | None = None) -> dict[str, tuple[datetime, Path]]:
    """归一化地址 -> 该来源最新一份抓取证据的 (抓取时间, 路径)；给出 day 时只看本地时区当天抓取的。"""
    newest = {}
    for path, artifact in state_docs.items(root / "evidence"):
        try:
            captured = datetime.fromisoformat(artifact["captured_at"].replace("Z", "+00:00"))
            if captured.tzinfo is None or captured > datetime.now(timezone.utc):
                continue
            if day is not None and captured.astimezone().date() != day:
                continue
            canonical = normalize_source_url(artifact["url"])
            if canonical not in newest or captured > newest[canonical][0]:
                newest[canonical] = (captured, path)
        except (KeyError, TypeError, ValueError):
            continue
    return newest


def _enqueue_quality_event(root: Path, event_id: str, url: str, artifact_path: Path, reasons: list,
                           requested_at: str | None) -> bool:
    """建一个数据质量复查事件；同一 event_id 已存在时不改动并返回 False。"""
    event_path = root / "events" / (event_id + ".json")
    if state_docs.exists(event_path):
        return False
    atomic_json(event_path, {"event_id":event_id,"url":url,"status":"pending",
                "change_type":"data_quality_recheck","created_at":now(),
                "artifact_id":artifact_path.stem,"artifact_path":str(artifact_path),
                "quality_reasons":reasons,"quality_requested_at":requested_at})
    return True


def enqueue_data_quality_rechecks(root: Path) -> int:
    """The shared queue owns status; Monitor adds durable evidence events only."""
    queue = read_json(root / "data_quality" / "recheck_queue.json", {})
    entries = queue.get("entries", []) if isinstance(queue, dict) else queue
    newest = newest_evidence(root, datetime.now().astimezone().date())
    queued = 0
    for row in entries:
        if row.get("source_kind") != "promotion" or row.get("status") not in {"pending", "review"}:
            continue
        key = normalize_source_url(row["source_url"])
        if key not in newest:
            continue
        artifact_path = newest[key][1]
        event_id = digest(["data-quality-recheck", key, row.get("requested_at"), artifact_path.stem])
        queued += _enqueue_quality_event(root, event_id, row["source_url"], artifact_path,
                                         row.get("reasons", []), row.get("requested_at"))
    return queued


def manual_recheck_requests(root: Path) -> list[tuple[Path, dict]]:
    """待处理的人工复查请求 [(请求文件, 内容)]，按文件名开头的 UTC 时间从旧到新。"""
    return [(path, read_json(path)) for path in sorted((Path(root) / RECHECK_REQUEST_DIR).glob("*.json"))]


def manual_recheck_urls(root: Path) -> set[str]:
    return {request["source_url"] for _, request in manual_recheck_requests(root)}


def enqueue_manual_rechecks(root: Path) -> int:
    """请求时间之后有该来源的抓取证据时建复查事件，请求连同事件 ID 存为 qa_recheck_request 记录后删除请求文件；
    没有新证据的请求保留到下次运行。返回新建的事件数。"""
    requests = manual_recheck_requests(root)
    if not requests:
        return 0
    newest = newest_evidence(root)
    queued = 0
    # 从旧到新建事件：同一来源有多个请求时，事件选择保留最新请求的事件
    for path, request in requests:
        key = normalize_source_url(request["source_url"])
        if key not in newest or newest[key][0] <= _parse_time(request["requested_at"]):
            continue
        artifact_path = newest[key][1]
        event_id = digest(["manual-qa-recheck", key, request["requested_at"], artifact_path.stem])
        reasons = ["manual_qa"] + ([request["note"]] if request["note"] else [])
        queued += _enqueue_quality_event(root, event_id, request["source_url"], artifact_path, reasons,
                                         request["requested_at"])
        add_record(root, "qa_recheck_request", {**request, "event_id": event_id}, subject=path.name)
        path.unlink()
    return queued
