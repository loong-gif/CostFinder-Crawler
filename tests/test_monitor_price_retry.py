"""Failure limits through the actual monitor/event entry points; no network."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from monitor_health_support import monitor_services  # noqa: F401
from scripts import run_monitor_price_sync as runner
from scripts.firecrawl_self_hosted_monitor import run_monitor
from utils.monitor_capture_record import enqueue
from utils.monitor_changes import CHANGED
from utils.monitor_event_queue import retry_failed_scrape_urls
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.state_db import latest_record

URL = "https://a.test/specials"
# 写入校验接受的空计划：失败次数在生成 SQL 之后结算，计划必须能生成 SQL 才算处理成功
READY_PLAN = {"schema_version": 1, "status": "ready", "source": {"business_id": 1, "url": URL},
              "before": {"promotions": [], "offers": [], "items": [], "services": []},
              "operations": [], "review": []}
CONFIG = {"schema_version": 1, "monitors": {"daily": {"targets": [{"urls": [URL]}]}}}
SNAPSHOT = {"promotions": [], "offers": [], "items": [], "services": [],
            "businesses": [{"business_id": 1, "website": "a.test"}], "confirmations": [], "audit": [],
            "service_names": ["Botox", "Others"]}


def capture_browser_unavailable(*args, **kwargs):
    # 抓取阶段的 ego-lite 渲染在测试中不可用：页面只有爬虫正文
    raise RuntimeError("rendered_browser_unavailable")


def setup_event(root, event_id="1", url=URL):
    artifact = root / "evidence" / (event_id + ".json")
    atomic_json(artifact, {"url": url, "captured_at": datetime.now(timezone.utc).isoformat(),
                          "markdown": "Botox $12/unit"})
    path = root / "events" / (event_id + ".json")
    atomic_json(path, {"event_id": event_id, "status": "pending", "url": url,
                       "artifact_path": str(artifact), "created_at": datetime.now(timezone.utc).isoformat()})
    return path


def test_three_failed_runs_pause_hourly_fetch_and_weekly_success_resets(tmp_path, monkeypatch):
    class Monitor:
        failing = True
        calls = 0
        def __init__(self, *args): pass
        def scrape_document(self, url):
            Monitor.calls += 1
            if Monitor.failing:
                raise TimeoutError("page_timeout")
            return {"success": True, "data": {"markdown": "Botox $12/unit"}}
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor", Monitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep", lambda _: None)
    def capture():
        return run_monitor(CONFIG, "daily", api_url="x", api_key="", state_dir=tmp_path,
                           timeout=1, limit=None, workers=1)
    for count in range(1, 4):
        assert capture()["error"] == 1
        selected = retry_failed_scrape_urls(tmp_path, CONFIG)
        assert selected == ({URL} if count < 3 else set())
        assert RetryLimits(tmp_path).get("scrape", URL)["consecutive_failures"] == count
    assert Monitor.calls == 6  # Each failed page run still has two HTTP attempts.
    assert RetryLimits(tmp_path).paused_sources()[0]["hourly_retry_paused"] is True
    # The next weekly capture is not filtered by the hourly limit.
    assert capture()["error"] == 1
    assert retry_failed_scrape_urls(tmp_path, CONFIG) == set()
    Monitor.failing = False
    assert capture()["successful_urls"] == [URL]
    assert retry_failed_scrape_urls(tmp_path, CONFIG) == set()
    assert not RetryLimits(tmp_path).paused("scrape", URL)
    Monitor.failing = True
    capture()
    assert retry_failed_scrape_urls(tmp_path, CONFIG) == {URL}
    assert RetryLimits(tmp_path).get("scrape", URL)["consecutive_failures"] == 1


def test_existing_failure_history_and_fresh_evidence_event_cannot_bypass_scrape_cap(tmp_path):
    for n in range(3):
        atomic_json(tmp_path / "failed_evidence" / f"{n}.json",
                    {"url": URL, "captured_at": f"2026-10-11T0{n}:00:00+00:00", "error": "timeout"})
    atomic_json(tmp_path / "events/1.json", {"event_id": "1", "status": "retryable", "url": URL,
                                            "retry_reason": "fresh_scrape_required"})
    assert retry_failed_scrape_urls(tmp_path, CONFIG) == set()
    # URL spelling changes do not reset the same source's limit.
    alternate = {"monitors": {"daily": {"targets": [{"urls": ["http://www.a.test/specials/"]}]}}}
    assert retry_failed_scrape_urls(tmp_path, alternate) == set()
    assert RetryLimits(tmp_path).paused("scrape", "http://www.a.test/specials/")


def test_render_failure_limit_survives_new_events_and_weekly_fresh_success_resets(tmp_path, monkeypatch):
    path = setup_event(tmp_path)
    calls = []
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: calls.append("browser") or {"accessible": False})
    for count in range(1, 4):
        runner.process_events(tmp_path, SNAPSHOT, retryable_only=count > 1)
        assert len(calls) == count
    assert RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(path)["status"] == "retryable"
    # 新事件引用失败前的证据，地址写法变化也不能解除暂停。
    newer = tmp_path / "events/2.json"
    enqueue(tmp_path, {"url": "http://www.a.test/specials/"}, CHANGED, "2", "1",
            Path(read_json(path)["artifact_path"]))
    runner.process_events(tmp_path, SNAPSHOT)
    runner.process_events(tmp_path, SNAPSHOT, retryable_only=True)
    assert len(calls) == 3 and read_json(newer)["status"] == "pending"
    fresh = tmp_path / "evidence/fresh.json"
    atomic_json(fresh, {"url": URL, "captured_at": datetime.now(timezone.utc).isoformat(), "markdown": "fresh $12"})
    monkeypatch.setattr(runner, "render_page", lambda url, *a, **k: calls.append("browser") or {"accessible": True, "final_url": url})
    seen = []
    monkeypatch.setattr(runner, "extract_evidence", lambda artifact, *a: seen.append(artifact["markdown"]) or {})
    monkeypatch.setattr(runner, "build_plan", lambda *a, **k: dict(READY_PLAN))
    runner.process_events(tmp_path, SNAPSHOT, retryable_only=True)
    assert len(calls) == 4 and seen == ["fresh $12"]
    assert not RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(newer)["artifact_path"] == str(fresh)


def test_failed_weekly_capture_does_not_reopen_processing_pause(tmp_path, monkeypatch, monitor_services):
    from scripts.firecrawl_self_hosted_monitor import ScrapeFailure
    limits = RetryLimits(tmp_path)
    for _ in range(3): limits.failed("processing", URL, "page_not_accessible")
    paused_path = setup_event(tmp_path)
    artifact_path = read_json(paused_path)["artifact_path"]
    artifact = read_json(Path(artifact_path))
    artifact["captured_at"] = "2026-10-10T00:00:00+00:00"
    atomic_json(Path(artifact_path), artifact)
    config = tmp_path / "config.json"; atomic_json(config, CONFIG)
    class Monitor:
        def __init__(self, *args): pass
        def scrape_document(self, url): raise ScrapeFailure("firecrawl_empty_markdown", {})
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor", Monitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep", lambda _: None)
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: pytest.fail("No successful weekly capture"))
    monkeypatch.setattr("utils.monitor_rendered_browser.render_page", capture_browser_unavailable)
    monkeypatch.setattr(runner, "database_snapshot", lambda: SNAPSHOT)
    monkeypatch.setattr("sys.argv", ["sync", "--state-dir", str(tmp_path), "--config", str(config), "--all-pages"])
    assert runner.main() == 2
    assert RetryLimits(tmp_path).get("processing", URL)["consecutive_failures"] == 3


def test_hourly_main_skips_capped_page_but_writes_independent_ready_source(tmp_path, monkeypatch, monitor_services):
    ready = "https://ready.test/specials"
    for n in range(3):
        atomic_json(tmp_path / "failed_evidence" / f"{n}.json",
                    {"url": URL, "captured_at": f"2026-10-11T0{n}:00:00+00:00", "error": "timeout"})
    limits = RetryLimits(tmp_path)
    for _ in range(3): limits.failed("processing", URL, "page_not_accessible")
    paused_path = setup_event(tmp_path)
    artifact_path = Path(read_json(paused_path)["artifact_path"])
    artifact = read_json(artifact_path)
    artifact["captured_at"] = "2026-10-10T00:00:00+00:00"
    atomic_json(artifact_path, artifact)
    paused_event = read_json(paused_path); paused_event["status"] = "retryable"; atomic_json(paused_path, paused_event)
    ready_path = setup_event(tmp_path, "ready", ready)
    event = read_json(ready_path); event["status"] = "retryable"; atomic_json(ready_path, event)
    config = tmp_path / "config.json"
    atomic_json(config, {"schema_version": 1, "monitors": {"daily": {"targets": [{"urls": [URL, ready]}]}}})
    monkeypatch.setattr(runner, "run_monitor", lambda *a, **k: pytest.fail("Capped page must not be scraped"))
    monkeypatch.setattr(runner, "database_snapshot", lambda: SNAPSHOT)
    monkeypatch.setattr(runner, "prepare_event", lambda path, *a: {"status": "ready", "operations": [], "review": []})
    writes = []
    monkeypatch.setattr(runner, "render_pending", lambda *a: writes.append("ready") or {"status": "pending_sql", "sql_path": "x.sql"})
    monkeypatch.setattr("sys.argv", ["sync", "--state-dir", str(tmp_path), "--config", str(config), "--retry-transient-only"])
    assert runner.main() == 0
    report = latest_record(tmp_path, "monitor_report", "failure_retry")
    assert writes == ["ready"]
    # 暂停的来源不进小时重试的报告，也不让退出码变成 2
    assert [row["url"] for row in report["sources"]] == [ready] and report["selected_events"] == 1
    assert read_json(paused_path)["status"] == "retryable"
    assert {r["retry_stage"] for r in report["paused_retries"]} == {"scrape", "processing"}
    # 暂停小时重试只是通知，每日任务继续抓取，不进审查清单
    assert latest_record(tmp_path, "review_queue", "failure_retry") == []


def pending_file_renderer(rendered):
    def render(plan, protections, state_dir):
        path = Path(state_dir) / "pending_sql" / f"{len(rendered)}_{plan['event_id']}.sql"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("-- plan\n")
        rendered.append(path)
        return {"status": "pending_sql", "sql_path": str(path)}
    return render


def test_pending_sql_event_waits_for_its_file_and_is_never_planned_or_rendered_twice(tmp_path, monkeypatch):
    path = setup_event(tmp_path)
    rendered = []
    monkeypatch.setattr(runner, "prepare_event", lambda p, *a: {"status": "ready", "operations": [], "review": [], "event_id": "1"})
    monkeypatch.setattr(runner, "render_pending", pending_file_renderer(rendered))
    runner.process_events(tmp_path, SNAPSHOT)
    assert read_json(path)["status"] == "pending_sql" and len(rendered) == 1
    monkeypatch.setattr(runner, "prepare_event", lambda *a: pytest.fail("A pending SQL file owns this source event"))
    monkeypatch.setattr(runner, "render_pending", lambda *a: pytest.fail("Rendered twice"))
    for _ in range(3):
        report = runner.process_events(tmp_path, SNAPSHOT)
        assert report["selected_events"] == 0
    # The session executed the file and marked it applied: the event completes without another render.
    from utils.pending_sql import mark_applied
    mark_applied(rendered[0])
    runner.process_events(tmp_path, SNAPSHOT)
    event = read_json(path)
    assert event["status"] == "completed" and event["receipt"]["sql_path"] == str(rendered[0])


def test_missing_pending_sql_file_reopens_the_event_for_one_new_render(tmp_path, monkeypatch):
    path = setup_event(tmp_path)
    rendered = []
    monkeypatch.setattr(runner, "prepare_event", lambda p, *a: {"status": "ready", "operations": [], "review": [], "event_id": "1"})
    monkeypatch.setattr(runner, "render_pending", pending_file_renderer(rendered))
    runner.process_events(tmp_path, SNAPSHOT)
    rendered[0].unlink()
    runner.process_events(tmp_path, SNAPSHOT)
    assert len(rendered) == 2 and read_json(path)["status"] == "pending_sql"


def test_hourly_main_rescrapes_paused_processing_after_24_hours_with_new_artifact(tmp_path, monkeypatch, monitor_services):
    limits = RetryLimits(tmp_path)
    for _ in range(3): limits.failed("processing", URL, "page_not_accessible")
    # 暂停处理满 24 小时的来源由小时重试重新抓取：抓到新正文即用它重新处理原事件
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    limits.state["processing"][normalize_source_url(URL)]["last_failed_at"] = day_ago
    limits.save()
    event_path = setup_event(tmp_path)
    old_artifact = read_json(event_path)["artifact_path"]
    artifact = read_json(Path(old_artifact)); artifact["captured_at"] = day_ago; atomic_json(Path(old_artifact), artifact)
    event = read_json(event_path); event["status"] = "retryable"; atomic_json(event_path, event)
    config = tmp_path / "config.json"; atomic_json(config, CONFIG)
    class Monitor:
        def __init__(self, *args): pass
        def scrape_document(self, url): return {"success": True, "data": {"markdown": "Fresh Botox $12/unit"}}
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor", Monitor)
    monkeypatch.setattr(runner, "database_snapshot", lambda: SNAPSHOT)
    monkeypatch.setattr(runner, "enqueue_expired_campaign_checks", lambda *a: 0)
    monkeypatch.setattr(runner, "render_page", lambda url, *a, **k: {"accessible": True, "final_url": url})
    monkeypatch.setattr("utils.monitor_rendered_browser.render_page", capture_browser_unavailable)
    seen = []
    monkeypatch.setattr(runner, "extract_evidence", lambda artifact, *a: seen.append(artifact["markdown"]) or {})
    monkeypatch.setattr(runner, "build_plan", lambda *a, **k: dict(READY_PLAN))
    monkeypatch.setattr("sys.argv", ["sync", "--state-dir", str(tmp_path), "--config", str(config), "--retry-transient-only"])
    assert runner.main() == 0
    assert seen == ["Fresh Botox $12/unit"]
    assert not RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(event_path)["artifact_path"] != old_artifact
    # 运行报告记下各阶段与每个事件各步骤的耗时（按实测设定各阶段的运行上限）
    report = latest_record(tmp_path, "monitor_report", "failure_retry")
    assert set(report["stage_seconds"]) == {"queue", "capture", "enqueue", "events", "remediation"}
    [event] = report["event_seconds"]
    assert event["url"] == URL and {"render", "extract", "plan", "total"} <= set(event)


def test_stale_recovery_stage_is_dropped_and_first_failure_time_is_kept(tmp_path):
    stale = {"url": URL, "consecutive_failures": 5, "last_reason": "request_rejected", "last_failed_at": "2026-10-01"}
    atomic_json(tmp_path / "retry_limits.json", {"schema_version": 1, "processing": {},
                                                 "recovery": {"a.test/specials": stale},
                                                 "scrape": {"b": {**stale, "url": "https://b.test"}}})
    limits = RetryLimits(tmp_path)
    assert [row["first_failed_at"] for row in limits.paused_sources()] == ["2026-10-01"]
    limits.state["scrape"] = {}
    for _ in range(3):
        limits.failed("processing", URL, "image_capture_incomplete")
    saved = json.loads((tmp_path / "retry_limits.json").read_text())
    assert "recovery" not in saved
    row, = RetryLimits(tmp_path).paused_sources()
    assert row["first_failed_at"] < row["last_failed_at"]
    for n in range(3):
        atomic_json(tmp_path / "failed_evidence" / f"{n}.json",
                    {"url": URL, "captured_at": f"2026-10-1{n}T00:00:00+00:00", "error": "ego_scrape_failed"})
    limits.refresh_scrapes({URL})
    assert limits.get("scrape", URL)["first_failed_at"] == "2026-10-10T00:00:00+00:00"


def paused_processing(root, url, failed_at, attempt_at=None):
    limits = RetryLimits(root)
    for _ in range(3):
        limits.failed("processing", url, "unsupported_price_evidence")
    limits.state["processing"][normalize_source_url(url)]["last_failed_at"] = failed_at.isoformat()
    limits.save()
    if attempt_at is not None:
        atomic_json(root / "evidence" / (normalize_source_url(url).replace("/", "_") + ".json"),
                    {"url": url, "captured_at": attempt_at.isoformat(), "markdown": "x"})


def test_paused_processing_is_recaptured_every_24_hours_oldest_attempt_first_with_a_limit(tmp_path):
    now_ = datetime.now(timezone.utc)
    urls = [f"https://{n}.test/specials" for n in range(4)]
    config = {"monitors": {"daily": {"targets": [{"urls": urls[:3]}]}}}
    paused_processing(tmp_path, urls[0], now_ - timedelta(days=3), now_ - timedelta(days=3))
    paused_processing(tmp_path, urls[1], now_ - timedelta(days=5), now_ - timedelta(days=5))
    paused_processing(tmp_path, urls[2], now_ - timedelta(days=2), now_ - timedelta(hours=3))  # 近 24 小时内抓取过
    paused_processing(tmp_path, urls[3], now_ - timedelta(days=9), now_ - timedelta(days=9))  # 不在监控配置里
    assert retry_failed_scrape_urls(tmp_path, config) == {urls[0], urls[1]}
    assert retry_failed_scrape_urls(tmp_path, config, paused_limit=1) == {urls[1]}


def test_prune_removes_sources_outside_the_monitor_config(tmp_path):
    limits = RetryLimits(tmp_path)
    limits.failed("processing", URL, "fresh_scrape_required")
    limits.failed("scrape", "https://gone.test/specials", "ego_scrape_failed")
    limits.failed("processing", "https://gone.test/specials", "page_not_accessible")
    limits.prune({"http://www.a.test/specials/"})
    assert set(RetryLimits(tmp_path).state["processing"]) == {normalize_source_url(URL)}
    assert RetryLimits(tmp_path).state["scrape"] == {}


def test_events_of_unmonitored_sources_are_superseded(tmp_path):
    kept = setup_event(tmp_path, "1")
    gone = setup_event(tmp_path, "2", "https://gone.test/specials")
    report = runner.process_events(tmp_path, SNAPSHOT, retryable_only=True, configured_urls={URL})
    assert report["selected_events"] == 0
    assert read_json(gone)["status"] == "superseded" and read_json(gone)["superseded_reason"] == "source_not_monitored"
    assert read_json(kept)["status"] == "pending"


def test_processing_counts_for_parallel_sources_are_all_persisted(tmp_path, monkeypatch):
    snapshot = {**SNAPSHOT, "businesses": [{"business_id": n, "website": f"{n}.test"} for n in range(3)]}
    for n in range(3): setup_event(tmp_path, str(n), f"https://{n}.test/specials")
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: {"accessible": False})
    runner.process_events(tmp_path, snapshot)
    assert len(RetryLimits(tmp_path).state["processing"]) == 3
    assert all(row["consecutive_failures"] == 1 for row in RetryLimits(tmp_path).state["processing"].values())
